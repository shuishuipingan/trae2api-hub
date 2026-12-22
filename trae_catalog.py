# -*- coding: utf-8 -*-
"""trae_catalog.py —— Trae 双区模型目录（运行时唯一入口）

一句话：目录是数据，不是代码。本模块只做四件事——读快照、建索引、
出 OpenAI /v1/models 条目、把客户端传来的模型名解析成上游 model_name。

数据来源（双区实测 · 见 .team/PROTOCOL.md 第八节）
--------------------------------------------------
trae_catalog_intl.json / trae_catalog_cn.json 由 _refresh_catalog.py 从本机
官方客户端 SQLite 缓存**只读**导出：

    国际版  %APPDATA%/Trae/User/globalStorage/state.vscdb
    国内版  %APPDATA%/Trae CN/User/globalStorage/state.vscdb

    ItemTable.key = "<uid>_AI.agent.model.model_list_map"
    value        = JSON: {分组 -> [模型对象, ...]}

实测分组：builder / builder_v3 / chat_v3 / code_reviewer /
code_review_summary / refactor / solo_agent。
"chat 面"按 CHAT_GROUPS_PRIORITY 逐组合并去重：

    国际版 10 个（chat_v3 / builder_v3 / builder 三组同集）
    国内版 20 个（chat_v3）

模型对象里**全是上游真字段**，本模块不造：
    name（上游 model_name）/ display_name / model_type / multimodal /
    context_window_size{max[],default} / context_window_tokens{dev,max} /
    max_tokens（上游自己的输出上限字段）/ is_default / is_new / status /
    selectable / reasoning_effort_config / features{...} / ...
官方目录**不含货币价格**：entry 的 price 恒为 None（缺失就留空，绝不编造）；
唯一与"钱"有关的是 features.consumption_rate.data.rate（信用消费倍率），
有就原样透传到 entry["consumption_rate"]，没有就是 None。

对外 API（网关只依赖这些，其余都是内部实现）
--------------------------------------------
    load_snapshot(realm)                读快照（按文件 mtime 缓存）
    models_for_realm(realm)             chat 面条目（/v1/models 用）
    all_models(realm)                   全部条目（含 solo_agent 等内部组）
    model_entry(model, realm=None)      OpenAI /v1/models 单条
    catalog_payload(realm)             {"object":"list","data":[...]}
    resolve_upstream_key(model, realm)  客户端名 -> 上游 model_name
    available_models(realm, ...)        账号诊断：官方实时目录，失败回落同区快照
    realm_exclusive_models(realm)       该区独占 key（另一区没有）
    key_realm_span(key) / model_realm(key)
    auto_realm_for_model(model, cur)    只在能明确判定时给区域（判不准就 None）
    snapshot_source(realm) / snapshot_report()
    set_account_provider(fn)            可选的按区选取诊断账号回调

命名解析（resolve_upstream_key）——**精确优先，绝不"就近猜"**：
    1) raw 与社会上游真名完全相等（大小写敏感）          -> 原样返回
    3) 快照 name / display_name / 别名完全相等（大小写不敏感）
    4) 去掉 " (显示名)" 尾巴、"vendor/" 前缀后重做 1~3
    5) 整名规范化（slug / 去标点 compact / 语义 token 集合）完全相等
    6) 都不中 -> 原样返回（交给上游，4023 就 4023，绝不乱映射）

    **不做子集/超集猜测**：deepseek-V3 就是 deepseek-V3，不会被猜成
    deepseek-V3.1（后者在快照里，但上游 model_list 里没有，猜过去就是 4023）。
    同理 "gpt-6" 不再自动展开成 gpt-6-astra —— 想要就写全名。

可用性（available）
-------------------
实时目录用于账号诊断，不改变默认列表、推理别名或自动换区。
遗漏模型保留快照状态；明确禁用仅影响该次账号诊断，未知模型仅供展示。

区域独占判定
------------
raw 数据里两区几乎不重叠（只有 minimax-m3 这类同名 key 双区都有），
所以"独占"是**算出来的**，不是写死的：
    realm_exclusive_models("cn")    # -> {key: display_name}
    is_exclusive_to(key, "cn")      # -> True/False
网关可用 auto_realm_for_model 做双区自动路由；同名同型号一律不猜。

自检 / 导出
-----------
    python trae_catalog.py                 # 打印双区清单 + 验收断言（退出码 0/1）
    python trae_catalog.py --payload cn    # 打印 /v1/models 的 JSON body
"""

from __future__ import annotations

from copy import deepcopy
import hashlib
import json
import os
import re
import threading

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------

REALMS = ("cn", "intl")

SNAPSHOT_FILES = {"intl": "trae_catalog_intl.json",
                  "cn": "trae_catalog_cn.json"}

#: chat 面分组优先级（前者优先；同 key 以先出现者为准）
CHAT_GROUPS_PRIORITY = ("chat_v3", "builder_v3", "builder")

#: 快照 schema 版本（结构变更时 +1，_refresh_catalog 会写入）
SNAPSHOT_SCHEMA = 1

#: 导出时丢弃的字段：客户端自定义模型可能带真实密钥，快照要进仓库，一律不落盘
DROP_FIELDS = ("sk", "ak", "base_url", "custom_model_id", "auth_type",
               "client_connect", "is_custom_base_url")

#: 语义匹配时视为"噪声"的 token（厂商/路由/状态词，不参与区分型号）
SOFT_TOKENS = frozenset((
    "aws", "azure", "vertex", "gcp", "google", "official", "latest",
    "preview", "beta", "trae", "api", "v1", "model",
))

_HERE = os.path.dirname(os.path.abspath(__file__))
_TOKEN_RE = re.compile(r"[^a-z0-9]+")
_BUILD_NUM_RE = re.compile(r"^\d{4,}$")

_SNAPSHOT_CACHE = {}        # realm -> {"path","mtime","size","data"}
_INDEX_CACHE = {}           # realm -> _Index
_LOCK = threading.RLock()

_AVAIL_CACHE = {}           # (realm, credential fingerprint, merge) -> result
_DYNAMIC_TTL = 600          # 账号诊断缓存默认秒数

_account_provider = None    # 网关注入：realm -> account dict（可为 None）


def _warn(msg):
    try:
        print("[trae-catalog] WARNING: %s" % msg)
    except Exception:
        pass


def normalize_realm(realm):
    """把任意区域写法归一成 "cn" / "intl"（未知一律按 cn，与旧行为一致）。"""
    value = str(realm or "").strip().lower()
    if value in ("intl", "international", "global", "us", "sg", "trae"):
        return "intl"
    return "cn"


# ---------------------------------------------------------------------------
# 文本规范化（解析用）
# ---------------------------------------------------------------------------

def _tokens(text):
    return [t for t in _TOKEN_RE.split(str(text or "").lower()) if t]


def name_slug(text):
    """小写 + 非字母数字压成 "-"： "Claude-Opus-4.7" -> "claude-opus-4-7"。"""
    return "-".join(_tokens(text))


def name_compact(text):
    """只留字母数字： "Claude-Opus-4.7" -> "claudeopus47"。"""
    return "".join(_tokens(text))


def name_canon(text):
    """语义 token 集合（排序元组）：去软词 + 去 4 位以上构建号。"""
    return tuple(sorted(t for t in _tokens(text)
                        if t not in SOFT_TOKENS and not _BUILD_NUM_RE.match(t)))


# ---------------------------------------------------------------------------
# 快照读取
# ---------------------------------------------------------------------------

def _empty_snapshot(realm, reason):
    return {"schema": SNAPSHOT_SCHEMA, "realm": realm,
            "generated_at": None, "source": {"kind": "missing", "reason": reason},
            "chat_groups": list(CHAT_GROUPS_PRIORITY), "primary_group": None,
            "models": []}


def _normalize_snapshot(raw, realm, path):
    """把文件内容归一成快照 dict（兼容裸 list 的旧格式）。"""
    if isinstance(raw, list):
        return {"schema": 0, "realm": realm, "generated_at": None,
                "source": {"kind": "bare-list", "file": os.path.basename(path)},
                "chat_groups": list(CHAT_GROUPS_PRIORITY), "primary_group": None,
                "models": [m for m in raw if isinstance(m, dict)]}
    if not isinstance(raw, dict):
        raise ValueError("snapshot is neither dict nor list")
    models = raw.get("models")
    if not isinstance(models, list):
        raise ValueError("snapshot has no 'models' list")
    raw["realm"] = raw.get("realm") or realm
    raw.setdefault("chat_groups", list(CHAT_GROUPS_PRIORITY))
    raw.setdefault("source", {"kind": "file"})
    raw["models"] = [m for m in models if isinstance(m, dict)]
    return raw


def load_snapshot(realm, path=None, force=False):
    """读取该区域快照（文件 mtime 变化会自动重载）。缺失时返回空快照并告警。"""
    realm = normalize_realm(realm)
    path = path or os.path.join(_HERE, SNAPSHOT_FILES[realm])
    with _LOCK:
        try:
            stat = os.stat(path)
            stamp = (stat.st_mtime, stat.st_size)
        except OSError:
            stamp = None
        cached = _SNAPSHOT_CACHE.get(realm)
        if (not force and cached and cached["path"] == path
                and cached["stamp"] == stamp and stamp is not None):
            return cached["data"]
        if stamp is None:
            _warn("snapshot %s 不存在：该区 /v1/models 将为空（跑 _refresh_catalog.py）"
                  % os.path.basename(path))
            data = _empty_snapshot(realm, "file-missing")
        else:
            try:
                with open(path, encoding="utf-8") as fh:
                    raw = json.load(fh)
                data = _normalize_snapshot(raw, realm, path)
            except Exception as exc:                       # noqa: BLE001
                _warn("snapshot %s 读取失败(%s)：按空快照处理"
                      % (os.path.basename(path), exc.__class__.__name__))
                data = _empty_snapshot(realm, "unreadable")
        _SNAPSHOT_CACHE[realm] = {"path": path, "stamp": stamp, "data": data}
        _INDEX_CACHE.pop(realm, None)
        return data


def snapshot_source(realm):
    """该区快照的实际来源标签（只读，给 /v1/models 与诊断用）。"""
    src = load_snapshot(realm).get("source") or {}
    return str(src.get("kind") or "unknown")


def snapshot_report():
    """双区快照体检：来源 / 生成时间 / chat 条数 / 全量条数 / 分组。"""
    out = {}
    for realm in REALMS:
        snap = load_snapshot(realm)
        out[realm] = {
            "source": snapshot_source(realm),
            "generated_at": snap.get("generated_at"),
            "chat_models": len(models_for_realm(realm)),
            "all_models": len(all_models(realm)),
            "chat_groups": list(snap.get("chat_groups") or ()),
            "groups": sorted({g for m in all_models(realm)
                              for g in (m.get("groups") or ())}),
            "ambiguous_aliases": sorted(_index(realm).conflicts)[:20],
        }
    return out


# ---------------------------------------------------------------------------
# 条目整形（生成与运行时共用同一套逻辑）
# ---------------------------------------------------------------------------

def _as_int(value):
    return int(value) if isinstance(value, (int, float)) else None


def _max_of(values):
    nums = [int(v) for v in (values or ()) if isinstance(v, (int, float))]
    return max(nums) if nums else None


def _aliases_for(upstream_key, display_name):
    """显示名规范化别名 + 上游真名（去重，顺序：原样 -> slug -> compact）。"""
    out = []
    for candidate in (display_name, upstream_key):
        if not candidate:
            continue
        for form in (str(candidate).strip(), name_slug(candidate),
                     name_compact(candidate)):
            if form and form not in out:
                out.append(form)
    return out


def normalize_model(raw, groups=()):
    """把一个上游模型对象整成快照 entry（纯整形，不改语义、不补假值）。"""
    if not isinstance(raw, dict):
        raise TypeError("model entry must be a dict")
    entry = {k: v for k, v in raw.items() if k not in DROP_FIELDS}

    key = str(raw.get("name") or "").strip()
    display = str(raw.get("display_name") or "").strip()
    entry["upstream_key"] = key
    entry["key"] = key                      # 兼容旧调用（等价于 upstream_key）
    entry["name"] = key
    entry["display_name"] = display or key
    entry["groups"] = [g for g in groups]

    # 上下文窗口：官方同时给 context_window_size 与 context_window_tokens，取各自真值
    cws = raw.get("context_window_size") or {}
    toks = raw.get("context_window_tokens") or {}
    default_ctx = _as_int(cws.get("default")) or _as_int(toks.get("dev"))
    entry["context_window"] = default_ctx
    entry["context_window_max"] = _max_of(cws.get("max")) or _as_int(toks.get("max"))

    # 多模态 / 思考能力：优先 features（结构化），退回顶层布尔
    feats = raw.get("features") or {}
    mm = raw.get("multimodal")
    if mm is None:
        mm = bool((feats.get("multimodal") or {}).get("enable"))
    entry["multimodal"] = bool(mm)

    rec = raw.get("reasoning_effort_config") or {}
    supported = rec.get("support_thinking")
    if supported is None:
        supported = bool((feats.get("reasoning") or {}).get("enable"))
    entry["thinking"] = {
        "supported": bool(supported),
        "options": list(rec.get("options") or ()),
        "default_level": rec.get("default_level"),
    }

    rate = ((feats.get("consumption_rate") or {}).get("data") or {}).get("rate")
    entry["consumption_rate"] = rate if isinstance(rate, (int, float)) else None
    entry["price"] = None                   # 官方目录无货币价格 —— 留空
    entry["enabled"] = bool(raw.get("status")) and raw.get("selectable") is not False

    entry["model_type"] = raw.get("model_type")
    entry["is_default"] = bool(raw.get("is_default"))
    entry["is_new"] = bool(raw.get("is_new"))
    entry["status"] = bool(raw.get("status"))
    entry["aliases"] = _aliases_for(key, entry["display_name"])
    return entry


def build_snapshot(realm, groups_map, source=None, generated_at=None):
    """由「分组 -> 原始模型对象」生成快照 dict（_refresh_catalog.py 调用）。"""
    realm = normalize_realm(realm)
    if not isinstance(groups_map, dict):
        raise TypeError("groups_map must be {group: [model, ...]}")
    chat_groups = [g for g in CHAT_GROUPS_PRIORITY if groups_map.get(g)]
    chat_groups += [g for g in groups_map
                    if g not in CHAT_GROUPS_PRIORITY and groups_map.get(g)]

    seen = {}                                # key -> entry
    counts = {}
    for group in chat_groups:
        items = groups_map.get(group)
        if not isinstance(items, list):
            continue
        counts[group] = len(items)
        for raw in items:
            if not isinstance(raw, dict):
                continue
            key = str(raw.get("name") or "").strip()
            if not key:
                continue
            if key in seen:
                if group not in seen[key]["groups"]:
                    seen[key]["groups"].append(group)
                continue
            seen[key] = normalize_model(raw, [group])

    primary = chat_groups[0] if chat_groups else None
    for entry in seen.values():
        # chat 面 = **主 chat 组**的成员（实测：intl chat_v3/builder 同集 10，
        # cn chat_v3 = 20；builder_v3 另有 kimi-k2.6 等 4 个，仍留在 all_models
        # 里可解析、可点名，只是默认不进 /v1/models —— 口径与验收一致）。
        entry["chat"] = entry["groups"][:1] == [primary]
        entry["realm"] = realm

    models = list(seen.values())
    models.sort(key=lambda e: (0 if e["chat"] else 1,
                               0 if e["is_default"] else 1,
                               str(e["display_name"]).lower()))
    return {
        "schema": SNAPSHOT_SCHEMA,
        "realm": realm,
        "generated_at": generated_at,
        "source": dict(source or {}, groups=counts),
        "chat_groups": [g for g in chat_groups if g in CHAT_GROUPS_PRIORITY],
        "primary_group": primary,
        "models": models,
    }


# ---------------------------------------------------------------------------
# 索引与解析
# ---------------------------------------------------------------------------

class _Index(object):
    """一个区域的查表结构；冲突的别名不会被采用（记在 conflicts 里）。"""

    __slots__ = ("realm", "models", "by_key", "by_lower", "by_slug",
                 "by_compact", "by_canon", "conflicts")

    def __init__(self, realm, models):
        self.realm = realm
        self.models = models
        self.by_key = {}
        self.by_lower = {}
        self.by_slug = {}
        self.by_compact = {}
        self.by_canon = {}
        self.conflicts = set()

        chat_first = sorted(models, key=lambda m: (0 if m.get("chat") else 1,
                                                   0 if m.get("is_default") else 1))
        for entry in chat_first:
            key = entry.get("upstream_key")
            if not key:
                continue
            self.by_key[key] = entry
            names = [key, entry.get("display_name")] + list(entry.get("aliases") or ())
            for raw_name in names:
                if not raw_name:
                    continue
                self._put(self.by_lower, str(raw_name).strip().lower(), key)
                self._put(self.by_slug, name_slug(raw_name), key)
                self._put(self.by_compact, name_compact(raw_name), key)
            canon = name_canon(entry.get("display_name") or key)
            if canon:
                self._put(self.by_canon, canon, key)

    def _put(self, table, token, key):
        if not token:
            return
        current = table.get(token)
        if current is None:
            table[token] = key
        elif current != key:
            # 先到先得：插入顺序已经把 chat 面 + 默认模型排在前面，
            # 所以官方 UI 上真会看到的名字一定解析到主用模型；
            # 冲突只记录用于体检，不丢映射（丢了等于"官方名字点不动"）。
            self.conflicts.add(token if isinstance(token, str)
                               else "-".join(str(t) for t in token))

    def resolve(self, model, fuzzy=True):
        """返回该索引里命中的 upstream_key，未命中返回 None。"""
        raw = str(model or "").strip()
        if not raw:
            return None
        if raw in self.by_key:
            return raw

        name = raw
        if " (" in name and name.endswith(")"):
            head = name.rsplit(" (", 1)[0].strip()
            if head:
                name = head
        if name in self.by_key:
            return name

        low = name.lower()

        if low in self.by_lower:
            return self.by_lower[low]

        if "/" in name:
            tail = name.rsplit("/", 1)[-1].strip()
            if tail and tail != name:
                hit = self.resolve(tail, fuzzy)
                if hit:
                    return hit

        if not fuzzy:
            return None
        # 只有"整名规范化后仍不等"的情况下才用 slug/compact/canon ——
        # 一律不做子集/超集猜测（deepseek-V3 != deepseek-V3.1）。
        for table, token in ((self.by_slug, name_slug(name)),
                             (self.by_compact, name_compact(name))):
            hit = table.get(token) if token else None
            if hit:
                return hit
        canon = name_canon(name)
        if canon:
            return self.by_canon.get(canon)
        return None


def _index(realm):
    realm = normalize_realm(realm)
    with _LOCK:
        index = _INDEX_CACHE.get(realm)
        if index is None:
            index = _Index(realm, all_models(realm))
            _INDEX_CACHE[realm] = index
        return index


def _entry_by_key(realm, key):
    return _index(realm).by_key.get(key)


# ---------------------------------------------------------------------------
# 对外：清单
# ---------------------------------------------------------------------------

def all_models(realm):
    """该区全部条目（chat 面 + solo_agent / code_reviewer / refactor 等内部组）。"""
    return list(load_snapshot(realm).get("models") or ())


def models_for_realm(realm):
    """该区 **chat 面** 条目（/v1/models 用）：国际版 10 / 国内版 20（实测）。"""
    return [m for m in all_models(realm) if m.get("chat")]


def display_names(realm):
    return {m["upstream_key"]: m.get("display_name") or m["upstream_key"]
            for m in models_for_realm(realm)}


def model_entry(model, realm=None, id_style="display"):
    """OpenAI /v1/models 单条。

    model 可以是条目 dict，也可以是任意客户端叫法（会先 resolve 成上游 key）。
    id_style="display"（默认）时 id 用官方显示名，upstream_key 永远是真名；
    id_style="upstream" 时 id 直接是上游 model_name（两种写法都能被 resolve）。
    """
    realm_hint = normalize_realm(realm) if realm else None
    entry = model if isinstance(model, dict) else None
    if entry is None:
        name = str(model or "").strip()
        key = resolve_upstream_key(name, realm=realm) if name else ""
        entry = _entry_by_key(realm_hint, key) if realm_hint else None
        if entry is None:
            for candidate in (("cn", "intl") if realm_hint is None else (realm_hint,)):
                entry = _entry_by_key(candidate, key)
                if entry is not None:
                    realm_hint = candidate
                    break
        if entry is None:
            # 未知模型：如实给最小条目，不臆造能力
            return {"id": name, "object": "model", "created": 0,
                    "owned_by": "trae-%s" % (realm_hint or "cn"),
                    "upstream_key": key or name, "key": key or name,
                    "display_name": name, "aliases": [name],
                    "known": False, "enabled": None, "groups": [],
                    "model_type": None, "multimodal": None,
                    "context_window": None, "context_window_max": None,
                    "max_tokens": None, "is_default": None, "is_new": None,
                    "status": None,
                    "thinking": {"supported": None, "options": [],
                                 "default_level": None},
                    "consumption_rate": None, "price": None,
                    "available": None}

    owner_realm = normalize_realm(realm or entry.get("realm") or "cn")
    key = entry.get("upstream_key") or entry.get("key") or ""
    model_id = entry.get("display_name") or key
    if str(id_style).lower() == "upstream":
        model_id = key
    snap = load_snapshot(owner_realm)
    created = snap.get("generated_at")
    available = entry.get("available")
    return {
        "id": model_id,
        "object": "model",
        "created": created if isinstance(created, int) else 0,
        "owned_by": "trae-%s" % owner_realm,
        "upstream_key": key,
        "key": key,
        "display_name": entry.get("display_name") or key,
        "aliases": list(entry.get("aliases") or ()),
        "model_type": entry.get("model_type"),
        "multimodal": entry.get("multimodal"),
        "context_window": entry.get("context_window"),
        "context_window_max": entry.get("context_window_max"),
        "max_tokens": entry.get("max_tokens"),
        "is_default": entry.get("is_default"),
        "is_new": entry.get("is_new"),
        "status": entry.get("status"),
        "enabled": entry.get("enabled"),
        "groups": list(entry.get("groups") or ()),
        "thinking": dict(entry.get("thinking") or {"supported": None,
                                                   "options": [],
                                                   "default_level": None}),
        "consumption_rate": entry.get("consumption_rate"),
        "price": entry.get("price"),
        "realm": owner_realm,
        "available": available,
        "known": True,
    }


def catalog_payload(realm, id_style="display", live=False, account=None,
                   fetcher=None, refresh=False):
    """完整 /v1/models body（含来源标注，便于看板/诊断）。

    live=False（默认）：只列快照 chat 面 —— 离线、确定、验收口径（10 / 20）。
    live=True：列 available_models 的结果 —— 每条带 available 标记，
      上游 model_list 里没有的模型 available=False（展示但不算可用）；
      account / fetcher / refresh 透传给 available_models。
    """
    realm = normalize_realm(realm)
    if live:
        entries, source = available_models(realm, account=account, fetcher=fetcher,
                                           refresh=refresh, with_source=True)
    else:
        entries, source = models_for_realm(realm), snapshot_source(realm)
    data = [model_entry(m, realm=realm, id_style=id_style) for m in entries]
    return {"object": "list", "data": data, "realm": realm,
            "count": len(data),
            "available_count": sum(1 for e in data if e.get("available") is True),
            "catalog_source": source}


# ---------------------------------------------------------------------------
# 对外：名字解析
# ---------------------------------------------------------------------------

def resolve_upstream_key(model, realm=None):
    """客户端模型名 -> 上游 model_name。

    realm 给定时先查该区，再查另一区（跨区指名的模型仍按真名返回，
    是否允许由网关的独占校验决定）；解析不出就原样返回，交给上游判 4023。
    """
    if not model:
        return "auto"
    raw = str(model).strip()
    if not raw:
        return "auto"
    order = ((normalize_realm(realm),) if realm else ("cn", "intl"))
    for candidate in order:
        hit = _index(candidate).resolve(raw)
        if hit:
            return hit
    return raw


def aliases_for(key, realm=None):
    """该模型可被接受的全部写法（真名 / 显示名 / 规范化名）。"""
    realm = normalize_realm(realm) if realm else None
    entry = _entry_by_key(realm, key) if realm else None
    if realm is None:
        for candidate in REALMS:
            entry = _entry_by_key(candidate, key)
            if entry is not None:
                break
    return list(entry.get("aliases") or (key,)) if entry else [key]


def known_client_names(realm=None):
    """该区所有可被接受的写法（快照 key / 显示名 / 别名）。"""
    names = set()
    for entry in (models_for_realm(realm) if realm else
                  all_models("cn") + all_models("intl")):
        names.add(entry.get("upstream_key") or entry.get("key"))
        names.update(entry.get("aliases") or ())
    names.discard(None)
    return names


# ---------------------------------------------------------------------------
# 对外：区域判定
# ---------------------------------------------------------------------------

def realm_keys(realm):
    return set(m.get("upstream_key") for m in models_for_realm(realm))


def key_realm_span(key):
    """该上游 key 出现在哪些区域的 chat 面： ('cn',) / ('intl',) / ('cn','intl')。"""
    return tuple(r for r in ("cn", "intl") if key in realm_keys(r))


def model_realm(key):
    """同 key_realm_span，名字更好读。"""
    return key_realm_span(key)


def realm_exclusive_models(realm):
    """该区独占的 chat 面模型 {key: display_name}（另一区没有同名 key）。"""
    realm = normalize_realm(realm)
    other = "intl" if realm == "cn" else "cn"
    theirs = realm_keys(other)
    return {m["upstream_key"]: m.get("display_name") or m["upstream_key"]
            for m in models_for_realm(realm) if m["upstream_key"] not in theirs}


def is_exclusive_to(key, realm):
    realm = normalize_realm(realm)
    other = "intl" if realm == "cn" else "cn"
    return key in realm_keys(realm) and key not in realm_keys(other)


def _exclusive(realm):
    return set(realm_exclusive_models(realm))


# 兼容旧名：惰性算好的独占集合（首次访问时按快照填充）
INTL_EXCLUSIVE = set()
CN_EXCLUSIVE = set()
INTL_EXCLUSIVE_PREFIXES = ("aws_", "gpt-", "gemini", "grok", "claude")
CN_EXCLUSIVE_PREFIXES = ("doubao-", "qwen", "glm-", "kimi", "mimo-", "step-",
                         "minimax", "deepseek")


def refresh_exclusive_sets():
    """重算并回填 INTL_EXCLUSIVE / CN_EXCLUSIVE（快照换文件后调用）。"""
    global INTL_EXCLUSIVE, CN_EXCLUSIVE
    INTL_EXCLUSIVE = _exclusive("intl")
    CN_EXCLUSIVE = _exclusive("cn")
    return INTL_EXCLUSIVE, CN_EXCLUSIVE


def exclusive_sets():
    """(intl 独占 key 集合, cn 独占 key 集合)，按当前快照实时计算。"""
    return refresh_exclusive_sets()


def auto_realm_for_model(model_id, current_realm):
    """只在能明确判定时给出目标区域，返回 (realm|None, reason)。

    规则：
      1) 名字只在某一个区能解析出来 -> 用该区；
      2) 两区都能解析 -> 若指向上游同一个 key，判为同名同型号，不路由；
         否则不猜（同名不同型号，猜错比不猜更糟）；
      3) 解析不出来 -> None。
    """
    if not model_id:
        return None, ""
    current = normalize_realm(current_realm)
    hits = {}
    for candidate in REALMS:
        hit = _index(candidate).resolve(str(model_id))
        if hit:
            hits[candidate] = hit
    if not hits:
        return None, ""
    if len(hits) == 1:
        only = next(iter(hits))
        if only != current:
            return only, "model '%s' 只在 %s 存在" % (model_id, only)
        return None, ""
    if len(set(hits.values())) == 1:
        return None, ""
    return None, ("'%s' 在两区指向不同上游（cn=%s / intl=%s）——不猜"
                  % (model_id, hits.get("cn"), hits.get("intl")))


# ---------------------------------------------------------------------------
# 对外：动态 model_list（CN 优先，失败回落快照）
# ---------------------------------------------------------------------------

class DynamicUnavailable(Exception):
    """动态 model_list 不可用（模块缺失 / 无账号 / 上游拒绝）。"""


def set_account_provider(fn):
    """网关注入「按区取账号」回调：fn(realm) -> account dict|None。"""
    global _account_provider
    _account_provider = fn


def _default_fetcher(realm, account=None):
    if account is None:
        raise DynamicUnavailable("no-account")
    import trae_client
    return trae_client.fetch_remote_models(account, realm)


def _coerce_model_list(payload):
    """把协议层返回值归一成 list[dict]（list / {"model_configs": [...]} 都收）。"""
    if isinstance(payload, dict):
        for key in ("model_configs", "models", "data", "model_list"):
            if isinstance(payload.get(key), list):
                payload = payload[key]
                break
        else:
            return []
    if not isinstance(payload, list):
        return []
    return [m for m in payload if isinstance(m, dict) and m.get("name")]


#: 公开别名（_refresh_catalog.py 生成侧与运行时共用同一套归一）
coerce_model_list = _coerce_model_list


def _normalize_live_raw(raw):
    """Select typed diagnostic fields; never retain account/transport configuration."""
    key = raw.get("name")
    if not isinstance(key, str) or not key.strip() or len(key) > 160:
        raise DynamicUnavailable("invalid-model")
    key = key.strip()
    row = {"name": key}
    for field in ("display_name", "model_type"):
        value = raw.get(field)
        if isinstance(value, str) and value.strip() and len(value) <= 256:
            row[field] = value.strip()
    for field in ("is_default", "is_new", "is_beta", "status", "selectable", "multimodal"):
        if type(raw.get(field)) is bool:
            row[field] = raw[field]
    for field in ("max_tokens",):
        if type(raw.get(field)) is int and raw[field] > 0:
            row[field] = raw[field]

    def positive(value):
        return value if type(value) is int and value > 0 else None

    sizes = raw.get("context_window_size")
    sizes = sizes if isinstance(sizes, dict) else {}
    tokens = raw.get("context_window_tokens")
    tokens = tokens if isinstance(tokens, dict) else {}
    maxima = sizes.get("max")
    if not isinstance(maxima, list):
        maxima = [maxima]
    default = positive(sizes.get("default")) or positive(tokens.get("dev"))
    maximum = max((positive(v) or 0 for v in maxima), default=0) or positive(tokens.get("max"))
    if default is not None:
        row["context_window"] = default
    if maximum is not None:
        row["context_window_max"] = maximum

    features = raw.get("features")
    if isinstance(features, str):
        try:
            features = json.loads(features)
        except ValueError:
            features = None
    features = features if isinstance(features, dict) else {}
    multimodal = features.get("multimodal")
    if ("multimodal" not in row and isinstance(multimodal, dict)
            and type(multimodal.get("enable")) is bool):
        row["multimodal"] = multimodal["enable"]
    reasoning = features.get("reasoning")
    rec = raw.get("reasoning_effort_config")
    rec = rec if isinstance(rec, dict) else {}
    thinking = {}
    if type(rec.get("support_thinking")) is bool:
        thinking["supported"] = rec["support_thinking"]
    elif isinstance(reasoning, dict) and type(reasoning.get("enable")) is bool:
        thinking["supported"] = reasoning["enable"]
    options = rec.get("options")
    if isinstance(options, list) and all(isinstance(v, str) and 0 < len(v) <= 40 for v in options):
        thinking["options"] = options
    if isinstance(rec.get("default_level"), str) and len(rec["default_level"]) <= 40:
        thinking["default_level"] = rec["default_level"]
    if thinking:
        row["thinking"] = thinking
    consumption = features.get("consumption_rate")
    data = consumption.get("data") if isinstance(consumption, dict) else None
    rate = data.get("rate") if isinstance(data, dict) else None
    if type(rate) in (int, float) and 0 <= rate < float("inf"):
        row["consumption_rate"] = rate

    groups = raw.get("functions")
    groups = groups if isinstance(groups, list) else []
    groups = [g for g in CHAT_GROUPS_PRIORITY if g in groups
              or g in (raw.get("chat_function"), raw.get("function"))]
    row["groups"] = groups
    return row


V5_MODEL_KEYS = frozenset({
    "minimax-m4", "minimax-m4-highspeed", "minimax-m3.1-flash",
    "glm-5.4", "qwen4-max", "qwen-3.6-plus", "kimi-k3.1-pro",
    "kimi-k3.1-pro-highspeed", "doubao-seed-2.2-turbo", "minimax-m2.7",
})


def _merge_dynamic(realm, items, source_tag):
    """Join advisory UI metadata to this realm's chat snapshot, never inference state."""
    known = {m["upstream_key"]: m for m in models_for_realm(realm)}
    merged = {}
    for raw in items:
        row = _normalize_live_raw(raw)
        key = row.pop("name")
        if key in merged:
            continue
        base = known.get(key)
        v5_key = key in V5_MODEL_KEYS
        entry = deepcopy(base) if base is not None else {
            "upstream_key": key, "key": key, "name": key, "display_name": key,
            "aliases": [key], "price": None,
        }
        if base is None and v5_key:
            # Issue #20: new CN models are callable via native v5/generate even
            # though the legacy llm_utils_chat table does not list them.
            entry.update({
                "solo_transport": "v5", "max_tokens": 64000,
                "context_window": row.get("context_window") or 116000,
                "thinking": {"supported": True, "options": [], "default_level": "high"},
                "enabled": True, "status": True, "selectable": True,
            })
        groups = list(dict.fromkeys([*(entry.get("groups") or []), *row.pop("groups")]))
        thinking = row.pop("thinking", {})
        if thinking:
            entry["thinking"] = {**(entry.get("thinking") or {}), **thinking}
        # No arbitrary live display name becomes a resolvable inference alias.
        if "display_name" in row:
            entry["catalog_display_name"] = row.pop("display_name")
        entry.update(row, groups=groups, realm=realm, dynamic=True, dynamic_source=source_tag,
                     chat=True, transport_known=(base is not None or v5_key),
                     catalog_only=(base is None and not v5_key))
        eligible = not (row.get("status") is False or row.get("selectable") is False)
        entry["catalog_eligible"] = eligible if not eligible or (
            row.get("status") is True and row.get("selectable") is True) else None
        entry["available"] = ((base is not None or v5_key) and eligible
                              and entry.get("enabled") is not False
                              and entry.get("status") is not False
                              and entry.get("selectable") is not False)
        merged[key] = entry
    return list(merged.values())


def _snapshot_copy(realm):
    return [dict(deepcopy(base), available=(base.get("enabled") is not False
                 and base.get("status") is not False and base.get("selectable") is not False),
                 dynamic=False) for base in models_for_realm(realm)]


def _account_key(account, realm):
    """Cache only when an account and credential can be identified; no raw token in keys."""
    if account is None:
        return None
    import trae_client
    data = trae_client._as_mapping(account)
    if trae_client.realm_of(data) != realm:
        raise DynamicUnavailable("account-realm-mismatch")
    token = trae_client._token(data)
    if not token:
        return None
    identity = json.dumps([trae_client._uid(data), token, data.get("device_id"),
                           data.get("machine_id"), data.get("proxy") or data.get("egress")],
                          default=str)
    return hashlib.sha256(identity.encode("utf-8")).digest()


def available_models(realm, account=None, fetcher=None, refresh=False,
                     ttl=None, merge=True, with_source=False):
    """Return one account's diagnostic catalog, or the same realm's snapshot."""
    from time import monotonic

    realm = normalize_realm(realm)
    if account is None and _account_provider is not None and fetcher is None:
        try:
            account = _account_provider(realm)
        except Exception:
            pass
    ttl = _DYNAMIC_TTL if ttl is None else ttl
    now = monotonic()
    cache_key = None
    try:
        if fetcher is None:
            fingerprint = _account_key(account, realm)
            if fingerprint is not None:
                cache_key = (realm, fingerprint, merge)
                with _LOCK:
                    cached = _AVAIL_CACHE.get(cache_key)
                    if not refresh and cached and now - cached[0] < ttl:
                        models, source = deepcopy(cached[1]), cached[2]
                        return (models, source) if with_source else models
        items = (fetcher or _default_fetcher)(realm, account)
        if not isinstance(items, list):
            items = _coerce_model_list(items)
        if not items or any(not isinstance(row, dict) for row in items):
            raise DynamicUnavailable("invalid-list")
        live = _merge_dynamic(realm, items, "remote_models")
        if merge:
            remaining = {m["upstream_key"]: m for m in live}
            models = [remaining.pop(base["upstream_key"], base) for base in _snapshot_copy(realm)]
            models.extend(remaining.values())
        else:
            models = live
        source = "dynamic"
    except Exception:
        models = _snapshot_copy(realm)
        source = "snapshot:unavailable"
    if cache_key is not None and source == "dynamic":
        with _LOCK:
            if len(_AVAIL_CACHE) >= 128:
                _AVAIL_CACHE.pop(next(iter(_AVAIL_CACHE)))
            _AVAIL_CACHE[cache_key] = (now, deepcopy(models), source)
    elif cache_key is not None:
        with _LOCK:
            _AVAIL_CACHE.pop(cache_key, None)
    return (models, source) if with_source else models


# ---------------------------------------------------------------------------
# 兼容垫片（旧 Qoder 时代的调用点还在用这些名字；语义按 Trae 数据重定义）
# ---------------------------------------------------------------------------

def reload():
    """丢掉快照/索引/可用集缓存并重算（快照文件被 _refresh_catalog 重写后调用）。"""
    with _LOCK:
        _SNAPSHOT_CACHE.clear()
        _INDEX_CACHE.clear()
        _AVAIL_CACHE.clear()
        _static_init()
        refresh_exclusive_sets()
    return snapshot_report()


def _static_init():
    global STATIC_CN_MODELS, STATIC_INTL_MODELS, STATIC_MODELS, MODEL_ALIASES
    STATIC_CN_MODELS = models_for_realm("cn")
    STATIC_INTL_MODELS = models_for_realm("intl")
    STATIC_MODELS = STATIC_CN_MODELS
    table = {}
    for entry in all_models("cn") + all_models("intl"):
        key = entry.get("upstream_key")
        for alias in entry.get("aliases") or ():
            table.setdefault(alias, key)
    MODEL_ALIASES = table
    return table


STATIC_CN_MODELS = []
STATIC_INTL_MODELS = []
STATIC_MODELS = []
MODEL_ALIASES = {}
_static_init()


def display_id(entry):
    """兼容旧接口：「上游真名 (显示名)」。"""
    key = entry.get("upstream_key") or entry.get("key") or ""
    name = entry.get("display_name") or ""
    return "%s (%s)" % (key, name) if name and name != key else key


def format_model_id(key, realm=None):
    entry = (_entry_by_key(normalize_realm(realm), key) if realm
             else _entry_by_key("cn", key) or _entry_by_key("intl", key))
    return display_id(entry) if entry else key


#: Trae 目录里没有"未开通原因"这类文案（Qoder 时代的常量保留为空串占位，
#: 让旧调用点不会 AttributeError；真需要提示文案请用 status/selectable 判断）。
OFFICIAL_DISABLED_REASON = ""


def official_description(key):
    """Trae 官方目录不含模型介绍文案 —— 返回空串（不编造）。"""
    return ""


def official_local_name(key):
    """Trae 官方目录不含本地化名 —— 返回空串（不编造）。"""
    return ""


# ---------------------------------------------------------------------------
# 自检
# ---------------------------------------------------------------------------

def selftest(verbose=True):
    """返回 (通过数, 失败列表)；打印双区清单与验收断言。"""
    passed, failures = 0, []

    def check(label, ok, detail=""):
        nonlocal passed
        if ok:
            passed += 1
            if verbose:
                print("  [OK] %s" % label)
        else:
            failures.append("%s %s" % (label, detail))
            if verbose:
                print("  [FAIL] %s %s" % (label, detail))

    intl = models_for_realm("intl")
    cn = models_for_realm("cn")
    if verbose:
        print("=" * 72)
        print("快照来源: %s" % json.dumps(snapshot_report(), ensure_ascii=False))
        print("-" * 72)
        for realm, entries in (("intl", intl), ("cn", cn)):
            print("[%s] chat 面 %d 个：" % (realm, len(entries)))
            for m in entries:
                print("   %-28s %-26s %-15s ctx=%-8s multi=%s %s"
                      % (m["upstream_key"], m["display_name"],
                         m.get("model_type"), m.get("context_window"),
                         m.get("multimodal"),
                         "*default" if m.get("is_default") else ""))
        print("-" * 72)
        print("独占: intl=%d cn=%d" % (len(_exclusive("intl")), len(_exclusive("cn"))))

    check("INTL chat 面 = 10", len(intl) == 10, "实际 %d" % len(intl))
    check("CN chat 面 = 20", len(cn) == 20, "实际 %d" % len(cn))
    check("resolve('Claude-Opus-4.7') -> aws_claude_4.7_opus",
          resolve_upstream_key("Claude-Opus-4.7") == "aws_claude_4.7_opus",
          resolve_upstream_key("Claude-Opus-4.7"))
    check("resolve 忽略大小写/标点",
          resolve_upstream_key("claude-opus-4-7") == "aws_claude_4.7_opus",
          resolve_upstream_key("claude-opus-4-7"))
    check("resolve 上游真名原样",
          resolve_upstream_key("aws_claude_4.7_opus") == "aws_claude_4.7_opus")
    check("resolve vendor/ 前缀",
          resolve_upstream_key("trae/Claude-Opus-4.7") == "aws_claude_4.7_opus")
    check("resolve ' (显示名)' 尾巴",
          resolve_upstream_key("aws_claude_4.7_opus (Claude-Opus-4.7)")
          == "aws_claude_4.7_opus")
    check("CN resolve Kimi-K3", resolve_upstream_key("Kimi-K3", "cn") == "kimi-k3",
          resolve_upstream_key("Kimi-K3", "cn"))
    check("CN resolve DeepSeek-V4-Pro -> *-Official",
          resolve_upstream_key("DeepSeek-V4-Pro", "cn") == "DeepSeek-V4-Pro-Official",
          resolve_upstream_key("DeepSeek-V4-Pro", "cn"))
    check("CN resolve Seed-2.1-Turbo",
          resolve_upstream_key("Seed-2.1-Turbo", "cn") == "Doubao-Seed-2.1-Turbo",
          resolve_upstream_key("Seed-2.1-Turbo", "cn"))
    check("精确名优先: deepseek-V3 不被猜成 deepseek-V3.1",
          resolve_upstream_key("deepseek-V3", "cn") == "deepseek-V3",
          resolve_upstream_key("deepseek-V3", "cn"))
    check("精确名优先: deepseek-V3-0324 原样",
          resolve_upstream_key("deepseek-V3-0324", "cn") == "deepseek-V3-0324",
          resolve_upstream_key("deepseek-V3-0324", "cn"))
    check("精确名优先: seed_m8 原样",
          resolve_upstream_key("seed_m8", "cn") == "seed_m8",
          resolve_upstream_key("seed_m8", "cn"))
    check("精确名优先: deepseek-R1 原样",
          resolve_upstream_key("deepseek-R1", "cn") == "deepseek-R1",
          resolve_upstream_key("deepseek-R1", "cn"))
    check("未知模型原样返回",
          resolve_upstream_key("mystery-model-9000") == "mystery-model-9000")
    check("空模型 -> auto", resolve_upstream_key("") == "auto")

    entry = model_entry("Claude-Opus-4.7", realm="intl")
    check("model_entry id = display_name", entry["id"] == "Claude-Opus-4.7", entry["id"])
    check("model_entry upstream_key", entry["upstream_key"] == "aws_claude_4.7_opus")
    check("model_entry 不含货币价格", entry.get("price") is None)
    check("model_entry 有 aliases", len(entry["aliases"]) >= 2)

    realm, _why = auto_realm_for_model("Claude-Opus-4.7", "cn")
    check("auto_realm: Claude-Opus-4.7 -> intl", realm == "intl", str(realm))
    realm2, _why2 = auto_realm_for_model("Kimi-K3", "intl")
    check("auto_realm: Kimi-K3 -> cn", realm2 == "cn", str(realm2))
    realm3, _why3 = auto_realm_for_model("minimax-m3", "cn")
    check("auto_realm: 双区同名 minimax-m3 不猜", realm3 is None, str(realm3))

    check("INTL 独占无 CN 模型",
          not (_exclusive("intl") & realm_keys("cn")),
          sorted(_exclusive("intl") & realm_keys("cn")))
    check("CN 独占含 kimi-k3", "kimi-k3" in _exclusive("cn"))
    check("INTL 独占含 aws_claude_4.7_opus",
          "aws_claude_4.7_opus" in _exclusive("intl"))
    check("key_realm_span('aws_claude_4.7_opus') == ('intl',)",
          key_realm_span("aws_claude_4.7_opus") == ("intl",),
          str(key_realm_span("aws_claude_4.7_opus")))

    check("resolve 官方重名显示名仍可解析（先到先得）",
          resolve_upstream_key("Gemini-2.5-Flash", "intl") in realm_keys("intl"),
          resolve_upstream_key("Gemini-2.5-Flash", "intl"))

    payload = catalog_payload("cn")
    check("catalog_payload cn 20 条", payload["count"] == 20, str(payload["count"]))
    check("catalog_payload intl 10 条",
          catalog_payload("intl")["count"] == 10)
    check("catalog_payload 每条 id 都能 resolve 回 upstream_key",
          all(resolve_upstream_key(e["id"], e["realm"]) == e["upstream_key"]
              for e in payload["data"]),
          [e["id"] for e in payload["data"]
           if resolve_upstream_key(e["id"], e["realm"]) != e["upstream_key"]])

    # --- available_models：动态 model_list 优先 / 失败回落快照 ---
    _fake = lambda realm, account: fake_live            # noqa: E731
    fake_live = [{"name": "kimi-k3", "display_name": "Kimi-K3-Live",
                  "model_type": "chat_model", "multimodal": True,
                  "status": True, "is_default": True},
                 {"name": "seed_m8", "display_name": "Doubao-1.5-pro",
                  "model_type": "chat_model", "multimodal": False,
                  "status": True, "is_default": False}]
    live, live_src = available_models(
        "cn", fetcher=_fake, refresh=True, with_source=True)
    live_map = {m["upstream_key"]: m for m in live}
    check("available_models 动态优先: 来源标注 source=dynamic",
          live_src == "dynamic", live_src)
    check("available_models 动态优先: 快照条目不被收缩（仍列 20+）",
          len([m for m in live if m.get("chat")]) >= 20,
          str(len(live)))
    check("live label does not change inference ID",
          live_map["kimi-k3"]["catalog_display_name"] == "Kimi-K3-Live"
          and live_map["kimi-k3"]["display_name"] != "Kimi-K3-Live")
    check("new live key is diagnostic only", live_map["seed_m8"]["available"] is False
          and live_map["seed_m8"]["catalog_only"] is True)
    check("partial UI data does not hide known models", live_map["glm-5.3"]["available"] is True)
    check("live aliases never enter inference", resolve_upstream_key("seed_M8", "cn") == "seed_M8"
          and model_entry("seed_m8", realm="cn")["known"] is False)
    payload_live = catalog_payload("cn", live=True, fetcher=_fake, refresh=True)
    check("diagnostic payload retains snapshot and new rows", payload_live["count"] >= 20)

    # --- 实时目录字段：context / thinking / rate / catalog_only ---
    fake_remote = [{
        "name": "glm-5.4", "display_name": "GLM-5.4", "multimodal": True,
        "status": True, "selectable": True, "functions": ["chat_v3"],
        "features": json.dumps({
            "multimodal": {"enable": True},
            "reasoning": {"enable": True},
            "consumption_rate": {"enable": True, "data": {"rate": 0.78}},
        }),
        "context_window_tokens": {"dev": 116000, "max": 1000000},
        "reasoning_effort_config": {
            "support_thinking": True,
            "options": ["light", "high", "extra_high"],
            "default_level": "high",
        },
    }]
    remote_models, remote_src = available_models(
        "cn", fetcher=lambda realm, account: fake_remote,
        refresh=True, with_source=True)
    remote_map = {m["upstream_key"]: m for m in remote_models}
    glm54 = remote_map.get("glm-5.4") or {}
    check("实时目录: source=dynamic", remote_src == "dynamic", remote_src)
    check("实时目录: v5 新模型标记为可用 transport", 
          glm54.get("catalog_only") is False and glm54.get("available") is True
          and glm54.get("transport_known") is True
          and glm54.get("solo_transport") == "v5",
          (glm54.get("catalog_only"), glm54.get("transport_known"), glm54.get("solo_transport")))
    check("实时目录: context_window_tokens -> context_window",
          glm54.get("context_window") == 116000
          and glm54.get("context_window_max") == 1000000,
          (glm54.get("context_window"), glm54.get("context_window_max")))
    check("实时目录: reasoning_effort_config -> thinking",
          glm54.get("thinking", {}).get("options")
          == ["light", "high", "extra_high"]
          and glm54.get("thinking", {}).get("default_level") == "high",
          glm54.get("thinking"))
    check("实时目录: features JSON 里的 consumption_rate",
          glm54.get("consumption_rate") == 0.78,
          glm54.get("consumption_rate"))

    fallback, fb_src = available_models(
        "cn", fetcher=lambda realm, account: (_ for _ in ()).throw(
            DynamicUnavailable("no-account")),
        refresh=True, with_source=True)
    check("available_models 失败回落快照",
          len(fallback) == 20 and fb_src.startswith("snapshot:"), fb_src)

    empty, empty_src = available_models(
        "intl", fetcher=lambda realm, account: [], refresh=True,
        with_source=True)
    check("available_models 空清单也回落快照（intl 10）",
          len(empty) == 10 and empty_src.startswith("snapshot:"), empty_src)

    unknown = model_entry("no-such-model", realm="cn")
    check("model_entry 未知模型 known=False 且不编造",
          unknown["known"] is False and unknown["price"] is None
          and unknown["context_window"] is None)

    if verbose:
        print("=" * 72)
        print("SELFTEST: PASS=%d FAIL=%d" % (passed, len(failures)))
        for item in failures:
            print("  - " + item)
    return passed, failures


def _main(argv):
    if "--payload" in argv:
        idx = argv.index("--payload")
        realm = argv[idx + 1] if len(argv) > idx + 1 else "cn"
        print(json.dumps(catalog_payload(realm), ensure_ascii=False, indent=2))
        return 0
    _passed, failures = selftest()
    return 0 if not failures else 1


if __name__ == "__main__":
    import sys
    sys.exit(_main(sys.argv[1:]))
