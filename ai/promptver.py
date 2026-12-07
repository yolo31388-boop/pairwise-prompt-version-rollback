"""提示词版本与回滚核心模块。

设计原则（对应需求六条）：
1. 版本按内容快照：每个版本是内容的不可变快照，版本号由内容哈希寻址，
   相同内容复用同一版本，列表展示内容摘要而非仅修改时间。
2. 对比按差异高亮：基于 difflib 的逐行差异，带 +/- 高亮标记。
3. 回滚按新会话生效：回滚只移动“新会话指针”，正在运行的会话
   仍钉在各自创建时解析到的版本上，互不干扰。
4. 保存按乐观锁：保存需携带期望的 head 版本号，不匹配则冲突拒绝，
   后保存者必须基于最新 head 重试，不会静默覆盖。
5. 删除按引用保护：被会话或评测记录引用的版本禁止删除。
6. 历史按不可变：快照写入后不可修改，回滚本身也作为新事件追加，
   历史只可追加、不可改写。
"""

import copy
import difflib
import hashlib
import threading
import time


class OptimisticLockError(Exception):
    """保存时期望的 head 与实际 head 不一致（并发覆盖冲突）。"""


class ReferenceGuardError(Exception):
    """版本仍被会话或评测记录引用，禁止删除。"""


class ImmutableHistoryError(Exception):
    """试图修改已写入的不可变历史。"""


def _hash_content(content):
    return hashlib.sha256(content.encode("utf-8")).hexdigest()[:12]


class PromptVersionStore:
    """内容寻址、只可追加的提示词版本库。"""

    def __init__(self):
        self._lock = threading.RLock()
        self._versions = {}          # version_id -> 不可变快照 dict
        self._history = []           # 追加式事件日志（save/rollback/delete/eval）
        self._head = None            # 当前 head 版本
        self._pending = None         # 新会话应解析到的版本（回滚只改它）
        self._sessions = {}          # session_id -> 钉住的 version_id
        self._evals = {}             # eval_id -> {"version_id", "score"}
        self._next_session = 0
        self._next_eval = 0

    # ---- 1. 版本按内容快照 ----
    def save(self, content, expected_head="__unset__"):
        """保存内容快照。expected_head 用于乐观锁；相同内容复用已有版本。"""
        with self._lock:
            if expected_head != "__unset__" and expected_head != self._head:
                raise OptimisticLockError(
                    "期望 head=%r，实际 head=%r，保存被拒绝，请基于最新版本重试"
                    % (expected_head, self._head)
                )
            vid = "v-" + _hash_content(content)
            if vid not in self._versions:
                snapshot = {
                    "id": vid,
                    "content": content,
                    "parent": self._head,
                    "created_at": time.time(),
                    "summary": content.strip().splitlines()[0][:40] if content.strip() else "(空)",
                }
                self._versions[vid] = snapshot
                self._history.append({"op": "save", "version": vid,
                                      "parent": snapshot["parent"]})
            self._head = vid
            self._pending = vid
            return vid

    def get(self, version_id):
        snap = self._versions[version_id]
        return copy.deepcopy(snap)  # 返回副本，外部无法篡改内部快照

    @property
    def head(self):
        return self._head

    def list_versions(self):
        """版本列表：内容摘要 + 哈希 + 父版本，而不是只有最后修改时间。"""
        return [
            {"id": s["id"], "summary": s["summary"],
             "parent": s["parent"], "created_at": s["created_at"]}
            for s in (self._versions[v] for v in self._versions)
        ]

    # ---- 2. 对比按差异高亮 ----
    def diff(self, version_a, version_b):
        a = self._versions[version_a]["content"].splitlines()
        b = self._versions[version_b]["content"].splitlines()
        return [
            {"tag": line[0], "text": line[2:]}
            for line in difflib.ndiff(a, b)
            if line[0] in ("+", "-")  # 只保留高亮的增删行
        ]

    # ---- 3. 回滚按新会话生效 ----
    def open_session(self):
        """开启会话：解析并钉住当前 pending 版本，之后不再变化。"""
        with self._lock:
            self._next_session += 1
            sid = "s-%d" % self._next_session
            self._sessions[sid] = self._pending
            return sid

    def session_version(self, session_id):
        return self._sessions[session_id]

    def close_session(self, session_id):
        self._sessions.pop(session_id, None)

    def rollback(self, version_id):
        """回滚：只移动新会话指针并追加历史事件；进行中的会话不受影响。"""
        with self._lock:
            if version_id not in self._versions:
                raise KeyError("版本不存在: %r" % version_id)
            self._pending = version_id
            self._head = version_id
            self._history.append({"op": "rollback", "version": version_id})
            return version_id

    # ---- 5. 删除按引用保护 ----
    def record_eval(self, version_id, score):
        with self._lock:
            if version_id not in self._versions:
                raise KeyError("版本不存在: %r" % version_id)
            self._next_eval += 1
            eid = "e-%d" % self._next_eval
            self._evals[eid] = {"version_id": version_id, "score": score}
            self._history.append({"op": "eval", "eval": eid, "version": version_id})
            return eid

    def references(self, version_id):
        return {
            "sessions": sorted(s for s, v in self._sessions.items() if v == version_id),
            "evals": sorted(e for e, r in self._evals.items()
                            if r["version_id"] == version_id),
        }

    def delete(self, version_id):
        """删除版本：被任何会话或评测记录引用时拒绝。"""
        with self._lock:
            refs = self.references(version_id)
            if refs["sessions"] or refs["evals"]:
                raise ReferenceGuardError(
                    "版本 %r 仍被引用（会话 %s，评测 %s），禁止删除"
                    % (version_id, refs["sessions"], refs["evals"])
                )
            if version_id == self._pending:
                raise ReferenceGuardError("版本 %r 是当前生效版本，禁止删除" % version_id)
            del self._versions[version_id]
            self._history.append({"op": "delete", "version": version_id})
            return version_id

    # ---- 6. 历史按不可变 ----
    def history(self):
        """历史只读：返回深拷贝；事件只可追加，不提供修改入口。"""
        return copy.deepcopy(self._history)

    def mutate_history_forbidden(self, index, event):
        raise ImmutableHistoryError("历史不可变：只允许追加事件")

    # ---- 序列化 / 重建 ----
    def dump(self):
        return {
            "versions": copy.deepcopy(self._versions),
            "history": copy.deepcopy(self._history),
            "head": self._head,
            "pending": self._pending,
            "sessions": dict(self._sessions),
            "evals": copy.deepcopy(self._evals),
            "next_session": self._next_session,
            "next_eval": self._next_eval,
        }

    @classmethod
    def load(cls, data):
        store = cls()
        store._versions = copy.deepcopy(data.get("versions", {}))
        store._history = copy.deepcopy(data.get("history", []))
        store._head = data.get("head")
        store._pending = data.get("pending", store._head)
        store._sessions = dict(data.get("sessions", {}))
        store._evals = copy.deepcopy(data.get("evals", {}))
        store._next_session = data.get("next_session", len(store._sessions))
        store._next_eval = data.get("next_eval", len(store._evals))
        return store

    @classmethod
    def replay(cls, events):
        """按事件日志重放，重建确定性的版本状态。"""
        store = cls()
        for ev in events:
            op = ev.get("op")
            if op == "save":
                store.save(ev["content"],
                           expected_head=ev.get("expected_head", store._head))
            elif op == "rollback":
                store.rollback(ev["version"])
            elif op == "eval":
                store.record_eval(ev["version"], ev.get("score"))
            elif op == "delete":
                store.delete(ev["version"])
            else:
                raise ValueError("未知事件: %r" % (ev,))
        return store


# ---------------------------------------------------------------------------
# 入口函数：每个函数接收一个 store（或任意值，内部构造演示 store），
# 返回对应能力的结构化结果。
# ---------------------------------------------------------------------------

def _as_store(arg):
    return arg if isinstance(arg, PromptVersionStore) else _demo_store()


def _demo_store():
    store = PromptVersionStore()
    store.save("你是一个严谨的助手。\n逐条回答。")
    store.save("你是一个随意的助手。\n简短回答。")
    return store


def pvr_content_snapshot(*args):
    """版本按内容快照：相同内容得到相同版本号，列表展示内容摘要。"""
    store = _as_store(args[0] if args else None)
    content = "快照内容：按哈希寻址"
    vid1 = store.save(content)
    vid2 = store.save(content)  # 相同内容复用同一版本
    listing = store.list_versions()
    return {
        "version_id": vid1,
        "deduplicated": vid1 == vid2,
        "content_addressed": vid1 == "v-" + _hash_content(content),
        "listing_has_summary": all("summary" in v for v in listing),
        "versions": listing,
    }


def pvr_diff_highlight(*args):
    """对比按差异高亮：返回带 +/- 标记的增删行。"""
    store = _as_store(args[0] if args else None)
    va = store.save("行一\n行二\n行三")
    vb = store.save("行一\n行二改\n行四")
    diff = store.diff(va, vb)
    return {
        "from": va, "to": vb,
        "added": [d["text"] for d in diff if d["tag"] == "+"],
        "removed": [d["text"] for d in diff if d["tag"] == "-"],
        "highlighted": diff,
    }


def pvr_rollback_new_session(*args):
    """回滚按新会话生效：进行中的会话保持旧版本，新会话用回滚版本。"""
    store = _as_store(args[0] if args else None)
    v_old = store.save("旧版本提示词")
    v_new = store.save("新版本提示词（效果变差）")
    running = store.open_session()       # 正在跑的会话，钉在新版本
    store.rollback(v_old)                # 用户回滚
    fresh = store.open_session()         # 回滚后开的会话
    return {
        "rolled_back_to": v_old,
        "running_session_version": store.session_version(running),
        "new_session_version": store.session_version(fresh),
        "running_unaffected": store.session_version(running) == v_new,
        "new_session_uses_rollback": store.session_version(fresh) == v_old,
    }


def pvr_optimistic_lock(*args):
    """保存按乐观锁：基于过期 head 的保存被拒绝，不静默覆盖。"""
    store = _as_store(args[0] if args else None)
    base = store.head
    vid_a = store.save("用户A的修改", expected_head=base)   # A 先保存成功
    conflict = False
    try:
        store.save("用户B的修改", expected_head=base)       # B 基于旧 head，冲突
    except OptimisticLockError:
        conflict = True
    vid_b = store.save("用户B的修改", expected_head=vid_a)  # B 基于最新 head 重试
    return {
        "first_save": vid_a,
        "conflict_detected": conflict,
        "retry_save": vid_b,
        "head": store.head,
        "no_silent_overwrite": conflict and store.head == vid_b,
    }


def pvr_reference_guard(*args):
    """删除按引用保护：被评测/会话引用的版本禁止删除。"""
    store = _as_store(args[0] if args else None)
    vid = store.save("被引用的版本")
    eid = store.record_eval(vid, score=0.9)
    blocked = False
    try:
        store.delete(vid)
    except ReferenceGuardError:
        blocked = True
    orphan = store.save("无引用的版本")
    store.rollback(store.head if store.head != orphan else vid)
    # 让 orphan 既不是 pending 也无引用后再删
    store.save("另一个版本")  # 移动 pending
    deleted = store.delete(orphan)
    return {
        "protected_version": vid,
        "referencing_eval": eid,
        "delete_blocked": blocked,
        "unreferenced_deleted": deleted == orphan,
        "references": store.references(vid),
    }


def pvr_immutable_history(*args):
    """历史按不可变：快照与事件写入后不可改，回滚也是追加事件。"""
    store = _as_store(args[0] if args else None)
    v1 = store.save("第一版")
    store.save("第二版")
    store.rollback(v1)
    hist = store.history()
    snapshot = store.get(v1)
    snapshot["content"] = "外部篡改"  # 改的是深拷贝，不影响库内
    forbidden = False
    try:
        store.mutate_history_forbidden(0, {"op": "save"})
    except ImmutableHistoryError:
        forbidden = True
    return {
        "history_len": len(hist),
        "ops": [e["op"] for e in hist],
        "rollback_is_append": hist[-1]["op"] == "rollback",
        "snapshot_untouched": store.get(v1)["content"] == "第一版",
        "mutation_forbidden": forbidden,
    }


def load_promptver(*args):
    """从 dump 数据加载版本库；无数据时返回演示库的 dump 再加载。"""
    data = args[0] if args else None
    if not isinstance(data, dict) or "versions" not in data:
        data = _demo_store().dump()
    store = PromptVersionStore.load(data)
    return {"store": store, "versions": len(store.list_versions()),
            "head": store.head}


def build_promptver(*args):
    """从内容列表构建版本库（依次乐观锁保存）。"""
    contents = args[0] if args and isinstance(args[0], (list, tuple)) else [
        "初版提示词", "改进版提示词", "最终版提示词",
    ]
    store = PromptVersionStore()
    ids = [store.save(c, expected_head=store.head) for c in contents]
    return {"store": store, "version_ids": ids, "head": store.head}


def render_promptver(*args):
    """渲染版本列表：内容摘要 + 哈希 + 父子链，而非只有修改时间。"""
    store = _as_store(args[0] if args else None)
    lines = []
    for v in store.list_versions():
        marker = "*" if v["id"] == store.head else " "
        lines.append("%s %s <- %s | %s" % (
            marker, v["id"], v["parent"] or "(root)", v["summary"]))
    return "\n".join(lines)


def validate_promptver(*args):
    """校验版本库不变量：head 存在、父链完整、引用不虚指。"""
    store = _as_store(args[0] if args else None)
    problems = []
    ids = set(store._versions)
    if store.head is not None and store.head not in ids:
        problems.append("head 指向不存在的版本")
    for vid, snap in store._versions.items():
        if snap["parent"] is not None and snap["parent"] not in ids:
            problems.append("版本 %s 的父版本缺失" % vid)
    for sid, vid in store._sessions.items():
        if vid not in ids:
            problems.append("会话 %s 引用缺失版本" % sid)
    for eid, rec in store._evals.items():
        if rec["version_id"] not in ids:
            problems.append("评测 %s 引用缺失版本" % eid)
    return {"valid": not problems, "problems": problems}


def metrics_promptver(*args):
    """统计：版本数、会话数、评测数、历史事件数。"""
    store = _as_store(args[0] if args else None)
    return {
        "versions": len(store.list_versions()),
        "active_sessions": len(store._sessions),
        "evals": len(store._evals),
        "history_events": len(store.history()),
        "head": store.head,
    }


def audit_promptver(*args):
    """审计：把不可变历史展开为可读的审计记录。"""
    store = _as_store(args[0] if args else None)
    return [
        {"seq": i, "op": ev["op"], "version": ev.get("version"),
         "detail": {k: v for k, v in ev.items() if k not in ("op", "version")}}
        for i, ev in enumerate(store.history())
    ]


def fallback_promptver(*args):
    """兜底：当前版本不可用时回退到最近一个可用历史版本。"""
    store = _as_store(args[0] if args else None)
    versions = [v["id"] for v in store.list_versions()]
    current = store.head
    fallback_to = None
    if current is None or current not in store._versions:
        fallback_to = versions[-1] if versions else None
    else:
        fallback_to = current
    return {"current": current, "effective": fallback_to,
            "used_fallback": fallback_to != current}


def determinism_promptver(*args):
    """确定性：相同内容序列构建出的版本号完全一致。"""
    contents = ["甲", "乙", "丙"]
    a = build_promptver(contents)["version_ids"]
    b = build_promptver(list(contents))["version_ids"]
    return {"run_a": a, "run_b": b, "deterministic": a == b}


def replay_promptver(*args):
    """重放：按事件日志重建版本库，结果与直接构建一致。"""
    events = [
        {"op": "save", "content": "第一版"},
        {"op": "save", "content": "第二版"},
        {"op": "rollback", "version": "v-" + _hash_content("第一版")},
        {"op": "eval", "version": "v-" + _hash_content("第一版"), "score": 0.8},
    ]
    store = PromptVersionStore.replay(events)
    return {
        "store": store,
        "head": store.head,
        "history_events": len(store.history()),
        "replayed_to_rollback": store.head == "v-" + _hash_content("第一版"),
    }
