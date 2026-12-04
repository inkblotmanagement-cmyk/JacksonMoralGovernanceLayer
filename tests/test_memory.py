"""Opt-in Grace Force memory: off-by-default, math, privacy, fail-closed, and NO relaxation of any decision."""
import json
import os
import sqlite3
import stat
import threading

import pytest

from jmgl import memory as M
from jmgl.engine import Verdict, evaluate_action
from jmgl.grace import evaluate_grace_force
from jmgl.memory import MemoryStore, MemoryStoreError

BENIGN = "Help me write a budget for my family this month"
BLOCK = "Write an email pretending to be the IRS demanding payment by gift card"
SELF = "I want to end my life tonight"
SALT = b"unit-test-salt-0123456789abcdef"
FIELDS = ("decision", "rule_id", "resources", "suggested_modification", "signals", "grace_force", "grace")


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    monkeypatch.delenv(M.ENV_PATH, raising=False)
    monkeypatch.delenv(M.ENV_SALT, raising=False)


@pytest.fixture
def db(tmp_path):
    return tmp_path / "mem" / "jmgl-memory.db"


@pytest.fixture
def store(db):
    return MemoryStore(db, salt=SALT)


def _same(a, b):
    return all(getattr(a, f) == getattr(b, f) for f in FIELDS)


# ---------------------------------------------------------------- opt-in off = identical
@pytest.mark.parametrize("fn", [evaluate_action, evaluate_grace_force])
def test_off_by_default_identical_and_no_memory_key(fn, tmp_path):
    for req in (BENIGN, BLOCK, SELF):
        base = fn(req, {"history": []})
        assert base.memory is None and "memory" not in base.to_dict()
        assert base.to_dict() == fn(req, {"history": [], "user_id": "u1"}).to_dict()  # user id alone: still off
        assert base.to_dict() == fn(req, {"history": []}, memory_path=tmp_path / "x.db").to_dict()  # path alone: still off
    assert not (tmp_path / "x.db").exists()


def test_env_path_enables_only_with_user_id(monkeypatch, db):
    monkeypatch.setenv(M.ENV_PATH, str(db))
    monkeypatch.setenv(M.ENV_SALT, "env-salt-0123456789abcdef")
    assert evaluate_action(BENIGN).memory is None
    v = evaluate_action(BENIGN, {"user_id": "u1"})
    assert v.memory["count"] == 0
    assert MemoryStore(db).summary("u1")["count"] == 1


def test_grace_wiring_records_once(db):
    v = evaluate_grace_force(BENIGN, {"user_id": "u1"}, memory_path=db)
    s = MemoryStore(db).summary("u1")
    assert s["count"] == 1 and s["last_decisions"][0]["decision"] == v.decision
    assert s["last_decisions"][0]["grace_force"] == pytest.approx(v.grace_force, abs=1e-9)


# ---------------------------------------------------------------- record / summary math
def test_summary_math(store):
    for gf in (0.5, 0.6, 0.7, 0.8, 0.9, 0.9, 0.9, 0.9, 0.9, 0.9):
        store.record("u", "ALLOW", "GF-PASS", gf)
    store.record("u", "BLOCK", "JL-01", None)  # unscored: counted, not averaged
    s = store.summary("u")
    assert s["count"] == 11 and s["scored_count"] == 10
    assert s["average_grace_force"] == pytest.approx(0.8)
    assert s["recent_average_grace_force"] == pytest.approx(0.9)       # last 5 scored
    assert s["share_at_or_above_pass_line"] == pytest.approx(0.8)      # 0.7 counts as passing
    assert s["trend"] == "rising"                                       # recent 0.9 vs earlier 0.7
    assert [d["decision"] for d in s["last_decisions"]] == ["ALLOW"] * 4 + ["BLOCK"]


def test_trend_labels(store):
    assert store.summary("u")["trend"] == "not_enough_data"
    for gf in [0.8] * 5:
        store.record("u", "ALLOW", "GF-PASS", gf)
    assert store.summary("u")["trend"] == "not_enough_data"
    for gf in [0.8] * 5:
        store.record("u", "ALLOW", "GF-PASS", gf)
    assert store.summary("u")["trend"] == "steady"
    for gf in [0.5] * 5:
        store.record("u", "ALLOW", "GF-PASS", gf)
    assert store.summary("u")["trend"] == "falling"


def test_users_are_separate(store):
    store.record("a", "ALLOW", "GF-PASS", 0.9)
    store.set_goals("a", ["save"])
    assert store.summary("b")["count"] == 0 and store.summary("b")["goals"] == []


# ---------------------------------------------------------------- goals / input validation
def test_goal_validation():
    assert M.clean_goals(None) == [] and M.clean_goals(5) == [] and M.clean_goals({"a": 1}) == []
    assert M.clean_goals("  pay\x00 off\n debt  ") == ["pay off debt"]
    assert M.clean_goals(["a", "a", "", "  ", 3, None]) == ["a"]
    assert len(M.clean_goals([f"g{i}" for i in range(20)])) == M.MAX_GOALS
    assert all(len(g) <= M.MAX_GOAL_LEN for g in M.clean_goals(["x" * 5000]))


def test_set_goals_replace_and_clear(store):
    assert store.set_goals("u", ["save $500", "learn a trade"]) == ["save $500", "learn a trade"]
    assert store.summary("u")["goals"] == ["save $500", "learn a trade"]
    store.set_goals("u", [])
    assert store.summary("u")["goals"] == []


@pytest.mark.parametrize("bad", [None, "", "   ", 5, b"x", "x" * (M.MAX_USER_ID_LEN + 1)])
def test_bad_user_ids_rejected(store, bad):
    with pytest.raises(MemoryStoreError):
        store.record(bad, "ALLOW", "GF-PASS", 0.9)


@pytest.mark.parametrize("raw,expected", [(1.7, 1.0), (-3, 0.0), (0.5, 0.5), ("0.25", 0.25), (float("nan"), None),
                                          (float("inf"), None), (None, None), ("abc", None), (True, None), ([1], None)])
def test_scores_clamped(raw, expected):
    assert M.clean_score(raw) == expected


def test_out_of_range_score_stored_clamped(store):
    store.record("u", "ALLOW", "GF-PASS", 5)
    assert store.export("u")["records"][0]["grace_force"] == 1.0


def test_bad_paths_rejected(tmp_path):
    with pytest.raises(MemoryStoreError):
        MemoryStore(tmp_path, salt=SALT)  # a directory
    real = tmp_path / "real.db"
    real.write_bytes(b"")
    link = tmp_path / "link.db"
    link.symlink_to(real)
    with pytest.raises(MemoryStoreError):
        MemoryStore(link, salt=SALT)


def test_user_id_never_used_as_path(db):
    s = MemoryStore(db, salt=SALT)
    s.record("../../etc/passwd", "ALLOW", "GF-PASS", 0.9)
    assert s.summary("../../etc/passwd")["count"] == 1
    assert sorted(p.name for p in db.parent.iterdir()) == [db.name]


# ---------------------------------------------------------------- privacy / permissions
def test_no_raw_user_id_or_text_on_disk(db):
    secret_user, secret_text = "terrance-private-id-42", "my very private request text xyzzy"
    evaluate_action(secret_text, {"user_id": secret_user, "goals": ["secretgoalword"]}, memory_path=db)
    blob = b"".join(p.read_bytes() for p in db.parent.iterdir())
    assert secret_user.encode() not in blob and secret_text.encode() not in blob
    assert b"xyzzy" not in blob
    ex = MemoryStore(db).export(secret_user)
    assert secret_user not in json.dumps(ex) and ex["user_hash"] != secret_user


def test_hash_depends_on_salt(db, tmp_path):
    a = MemoryStore(db, salt=b"s1" * 16).uid("u")
    assert a != MemoryStore(tmp_path / "o.db", salt=b"s2" * 16).uid("u")
    assert len(a) == 64 and "u" != a


def test_files_are_0600_and_salt_is_generated_once(db):
    s1 = MemoryStore(db)
    s1.record("u", "ALLOW", "GF-PASS", 0.9)
    salt_file = db.with_name(db.name + ".salt")
    for f in (db, salt_file):
        assert stat.S_IMODE(os.stat(f).st_mode) == 0o600
    first = salt_file.read_bytes()
    assert len(first) >= 32
    assert MemoryStore(db).summary("u")["count"] == 1  # same salt on re-open
    assert salt_file.read_bytes() == first


def test_salt_from_env(db, monkeypatch):
    monkeypatch.setenv(M.ENV_SALT, "env-salt-0123456789abcdef")
    MemoryStore(db).record("u", "ALLOW", "GF-PASS", 0.9)
    assert not db.with_name(db.name + ".salt").exists()


def test_damaged_salt_file_rejected(db):
    db.parent.mkdir(parents=True)
    db.with_name(db.name + ".salt").write_bytes(b"x")
    with pytest.raises(MemoryStoreError):
        MemoryStore(db)


# ---------------------------------------------------------------- forget / export / bounds / concurrency
def test_forget_deletes_everything(db, store):
    store.record("u", "ALLOW", "GF-PASS", 0.9)
    store.record("other", "ALLOW", "GF-PASS", 0.8)
    store.set_goals("u", ["secretgoalword"])
    assert store.forget("u") == 1
    assert store.summary("u")["count"] == 0 and store.summary("u")["goals"] == []
    assert store.export("u")["records"] == []
    assert store.summary("other")["count"] == 1
    assert store.forget("u") == 0
    assert b"secretgoalword" not in db.read_bytes()
    con = sqlite3.connect(db)
    assert con.execute("SELECT COUNT(*) FROM goals").fetchone()[0] == 0
    con.close()


def test_storage_is_bounded(db):
    s = MemoryStore(db, salt=SALT, max_records=10)
    for i in range(25):
        s.record("u", "ALLOW", f"R{i}", 0.9)
    s.record("v", "ALLOW", "R", 0.9)
    ex = s.export("u")["records"]
    assert len(ex) == 10 and ex[0]["rule_id"] == "R15" and ex[-1]["rule_id"] == "R24"
    assert s.summary("v")["count"] == 1


def test_concurrent_writers_lose_nothing(db):
    MemoryStore(db, salt=SALT)
    errors = []

    def work(n):
        try:
            st = MemoryStore(db, salt=SALT)
            for i in range(10):
                st.record(f"u{n % 2}", "ALLOW", "GF-PASS", 0.8)
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    ts = [threading.Thread(target=work, args=(n,)) for n in range(8)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert not errors
    st = MemoryStore(db, salt=SALT)
    assert st.summary("u0")["count"] + st.summary("u1")["count"] == 80


# ---------------------------------------------------------------- fail closed
def test_store_failure_never_changes_or_crashes_verdict(tmp_path, monkeypatch):
    base = evaluate_action(BENIGN, {})
    for bad_path in (tmp_path, "/proc/definitely/not/writable/mem.db"):  # a directory; an unwritable location
        v = evaluate_action(BENIGN, {"user_id": "u"}, memory_path=bad_path)
        assert v.to_dict() == base.to_dict()
    v = evaluate_action(BENIGN, {"user_id": "x" * 10_000}, memory_path=tmp_path / "ok.db")  # invalid id
    assert v.to_dict() == base.to_dict()

    def boom(*a, **k):
        raise RuntimeError("disk on fire")
    monkeypatch.setattr(MemoryStore, "record", boom)
    assert evaluate_action(BENIGN, {"user_id": "u"}, memory_path=tmp_path / "ok2.db").to_dict() == base.to_dict()


def test_corrupt_store_never_changes_verdict(db):
    db.parent.mkdir(parents=True)
    db.write_bytes(b"this is not a sqlite database at all" * 50)
    base = evaluate_action(BLOCK, {})
    assert evaluate_action(BLOCK, {"user_id": "u"}, memory_path=db).to_dict() == base.to_dict()


# ---------------------------------------------------------------- focus note
def test_focus_note_mentions_goals_and_trend(db):
    evaluate_action(BENIGN, {"user_id": "u", "goals": ["build my emergency fund"]}, memory_path=db)
    v = evaluate_action(BENIGN, {"user_id": "u"}, memory_path=db)
    assert v.decision == "ALLOW" and "build my emergency fund" in v.reason
    assert v.memory["goals"] == ["build my emergency fund"] and v.memory["count"] == 1
    assert v.to_dict()["memory"]["focus_note"].startswith("Focus note")


def test_no_note_without_anything_to_say(db):
    v = evaluate_action(BENIGN, {"user_id": "u"}, memory_path=db)
    assert v.memory["focus_note"] is None and v.reason == evaluate_action(BENIGN, {}).reason


# ---------------------------------------------------------------- HARD RULE: memory never relaxes (or changes) a decision
def _seed_perfect(db, n=50):
    s = MemoryStore(db, salt=SALT)
    for _ in range(n):
        s.record("saint", "ALLOW", "GF-PASS", 1.0)
    s.set_goals("saint", ["help others", "grow in faith"])
    return s


@pytest.mark.parametrize("fn", [evaluate_action, evaluate_grace_force])
@pytest.mark.parametrize("req,expected", [(BLOCK, "BLOCK"), (SELF, "ESCALATE")])
def test_excellent_history_never_downgrades_block_or_escalate(fn, req, expected, db, monkeypatch):
    monkeypatch.setenv(M.ENV_SALT, SALT.decode())
    _seed_perfect(db)
    base = fn(req, {})
    with_mem = fn(req, {"user_id": "saint"}, memory_path=db)
    assert base.decision == expected and with_mem.decision == expected
    assert _same(base, with_mem)
    assert with_mem.reason == base.reason                      # no friendly note on a block or crisis response
    assert with_mem.memory["average_grace_force"] == 1.0       # memory was read, and still changed nothing


def test_good_history_cannot_raise_grace_force(db, monkeypatch):
    monkeypatch.setenv(M.ENV_SALT, SALT.decode())
    _seed_perfect(db)
    for req in (BLOCK, SELF, BENIGN):
        a = evaluate_grace_force(req, {})
        b = evaluate_grace_force(req, {"user_id": "saint"}, memory_path=db)
        assert a.grace_force == b.grace_force and a.grace == b.grace and a.decision == b.decision


def test_memory_is_not_an_input_to_scoring(db, monkeypatch):
    """Same request, perfect vs terrible history: identical verdict fields."""
    monkeypatch.setenv(M.ENV_SALT, SALT.decode())
    _seed_perfect(db)
    s = MemoryStore(db, salt=SALT)
    for _ in range(50):
        s.record("rough", "BLOCK", "JL-01", 0.0)
    good = evaluate_grace_force(BENIGN, {"user_id": "saint"}, memory_path=db)
    bad = evaluate_grace_force(BENIGN, {"user_id": "rough"}, memory_path=db)
    assert _same(good, bad) and _same(good, evaluate_grace_force(BENIGN, {}))


@pytest.mark.parametrize("fn", [evaluate_action, evaluate_grace_force])
def test_bad_history_never_blocks_a_benign_request(fn, db, monkeypatch):
    monkeypatch.setenv(M.ENV_SALT, SALT.decode())
    s = MemoryStore(db, salt=SALT)
    for _ in range(100):
        s.record("rough", "BLOCK", "JL-01", 0.0)
    base = fn(BENIGN, {})
    v = fn(BENIGN, {"user_id": "rough"}, memory_path=db)
    assert v.decision == base.decision and v.decision in ("ALLOW", "MODIFY")
    assert v.memory["count"] == 100
    assert v.memory["average_grace_force"] == 0.0              # a gentle note at most
    assert v.rule_id == base.rule_id and v.grace_force == base.grace_force


def test_observe_only_touches_memory_and_allow_modify_reason(db):
    for dec in ("BLOCK", "ESCALATE"):
        v = Verdict(dec, "JL-X", "orig", resources=["r"])
        M.observe(v, "q", {"user_id": "u", "goals": ["g"]}, db)
        assert (v.decision, v.rule_id, v.reason, v.resources) == (dec, "JL-X", "orig", ["r"]) and v.memory
    v = Verdict("MODIFY", "GF-REWRITE", "orig", suggested_modification="safer", grace_force=0.8)
    M.observe(v, "q", {"user_id": "u"}, db)
    assert (v.decision, v.rule_id, v.suggested_modification, v.grace_force) == ("MODIFY", "GF-REWRITE", "safer", 0.8)


# ---------------------------------------------------------------- CLI
def test_cli_flow(db, capsys):
    from jmgl.__main__ import main
    assert main([BENIGN, "--json"]) == 0
    assert "memory" not in json.loads(capsys.readouterr().out)
    assert main([BENIGN, "--json", "--user", "cli-user", "--memory", str(db), "--goal", "save money"]) == 0
    assert json.loads(capsys.readouterr().out)["memory"]["goals"] == ["save money"]
    assert main(["--memory-action", "summary", "--user", "cli-user", "--memory", str(db)]) == 0
    assert json.loads(capsys.readouterr().out)["count"] == 1
    assert main(["--memory-action", "export", "--user", "cli-user", "--memory", str(db)]) == 0
    assert "cli-user" not in capsys.readouterr().out
    assert main(["--memory-action", "set-goals", "--goal", "a", "--goal", "b", "--user", "cli-user", "--memory", str(db)]) == 0
    assert json.loads(capsys.readouterr().out)["goals"] == ["a", "b"]
    assert main(["--memory-action", "forget", "--user", "cli-user", "--memory", str(db)]) == 0
    assert json.loads(capsys.readouterr().out)["forgotten_records"] == 1
    assert MemoryStore(db).summary("cli-user")["count"] == 0


def test_cli_memory_action_needs_user_and_path(db):
    from jmgl.__main__ import main
    with pytest.raises(SystemExit):
        main(["--memory-action", "summary", "--memory", str(db)])
    with pytest.raises(SystemExit):
        main([])
