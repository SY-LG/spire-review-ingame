"""Practice-branch SpireAdvisor context prefix extraction & isolated TCP RPC replay."""
from __future__ import annotations

import base64
import hashlib
import json
from pathlib import Path
import socket
import struct
import time
from typing import Any, Mapping

import review

_U32 = struct.Struct("<I")
_OBS_MIN_HEADER = 28
_OBS_VERSION_OFFSET = 4
_OBS_VOCAB_HASH_OFFSET = 12
_OBS_CATALOG_HASH_OFFSET = 16
_OBS_EPISODE_STEP_OFFSET = 20
MAX_MESSAGE_BYTES = 4 * 1024 * 1024


def parse_obs_hashes(raw: bytes) -> tuple[int, int]:
    """Read (vocab_hash, catalog_hash) u32 fields from OBS v1 header offsets 12 and 16."""
    if len(raw) < _OBS_MIN_HEADER:
        raise ValueError(f"OBS frame too short ({len(raw)} bytes; need >= {_OBS_MIN_HEADER})")
    (version,) = _U32.unpack_from(raw, _OBS_VERSION_OFFSET)
    if version != 1:
        raise ValueError(f"Unsupported OBS frame version {version}; expected 1")
    return struct.unpack_from("<II", raw, _OBS_VOCAB_HASH_OFFSET)


def _parse_u32_hash(val: Any) -> int | None:
    if isinstance(val, bool) or val is None:
        return None
    if isinstance(val, int):
        return val & 0xFFFFFFFF
    if isinstance(val, str):
        s = val.strip()
        if not s:
            return None
        try:
            return int(s, 16 if s.lower().startswith("0x") else 10) & 0xFFFFFFFF
        except ValueError:
            return None
    return None


def remap_obs_header(raw: bytes, live_episode: int, live_step: int) -> bytes:
    """Remap OBS v1 binary frame header (episode_id at offset 20, step_id at offset 24)."""
    if len(raw) < _OBS_MIN_HEADER:
        raise ValueError(f"OBS frame too short ({len(raw)} bytes; need >= {_OBS_MIN_HEADER})")
    (version,) = _U32.unpack_from(raw, _OBS_VERSION_OFFSET)
    if version != 1:
        raise ValueError(f"Unsupported OBS frame version {version}; expected 1")
    if live_episode < 0 or live_step < 0:
        raise ValueError(f"Invalid remapped header ids: episode={live_episode}, step={live_step}")
    buf = bytearray(raw)
    struct.pack_into("<II", buf, _OBS_EPISODE_STEP_OFFSET, live_episode, live_step)
    return bytes(buf)


def _recv_exact(sock: socket.socket, n: int) -> bytearray:
    buf = bytearray(n)
    view = memoryview(buf)
    got = 0
    while got < n:
        k = sock.recv_into(view[got:])
        if k == 0:
            raise ConnectionError(f"Advisor TCP EOF after {got}/{n} bytes")
        got += k
    return buf


class AdvisorTcpClient:
    """Minimal synchronous TCP client speaking official SpireAdvisor protocol.py wire format."""

    def __init__(self, host: str = "127.0.0.1", port: int = 47800, timeout: float = 10.0) -> None:
        self.host = host
        self.port = int(port)
        self.timeout = float(timeout)
        self._sock: socket.socket | None = None

    def connect(self) -> "AdvisorTcpClient":
        s = socket.create_connection((self.host, self.port), timeout=self.timeout)
        s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        s.settimeout(self.timeout)
        self._sock = s
        return self

    def close(self) -> None:
        if self._sock is not None:
            try:
                self._sock.close()
            finally:
                self._sock = None

    def __enter__(self) -> "AdvisorTcpClient":
        return self.connect()

    def __exit__(self, *exc: object) -> None:
        self.close()

    def set_timeout(self, timeout: float) -> None:
        self.timeout = max(0.2, float(timeout))
        if self._sock is not None:
            self._sock.settimeout(self.timeout)

    def call(self, header: Mapping[str, Any], frame_bytes: bytes = b"") -> dict[str, Any]:
        if self._sock is None:
            raise RuntimeError("AdvisorTcpClient is not connected")
        jb = json.dumps(header, allow_nan=False, separators=(",", ":")).encode("utf-8")
        payload = _U32.pack(len(jb)) + jb + frame_bytes
        if len(payload) > MAX_MESSAGE_BYTES:
            raise ValueError(f"Request payload {len(payload)} exceeds {MAX_MESSAGE_BYTES}")
        self._sock.sendall(_U32.pack(len(payload)) + payload)

        head = _recv_exact(self._sock, _U32.size)
        (n,) = _U32.unpack(head)
        if n > MAX_MESSAGE_BYTES:
            raise ValueError(f"Response length {n} exceeds {MAX_MESSAGE_BYTES}")
        body = _recv_exact(self._sock, n)
        obj = json.loads(bytes(body).decode("utf-8"))
        if not isinstance(obj, dict):
            raise ValueError(f"Advisor response must be JSON object, got {type(obj).__name__}")
        return obj


def extract_floor_prefix(
    advisor_session: str,
    floor: int,
    target_serial: int,
    *,
    advisor_dir: Path | None = None,
    advisor_mod: Path | None = None,
    burst: bool = False,
    run_path: Path | None = None,
    prepared=None,
) -> tuple[dict[str, Any] | None, str | None]:
    """Extract the strict current-TOTAL_FLOOR effective non-peek prefix before target_serial.

    Four-category fail-closed classification for frames with serial < target_serial on the same
    (episode_id, TOTAL_FLOOR):
      1. automatic == True (-auto.bin): confirmed Auto peek -> skip.
      2. not automatic and actual and 0 <= chosen < n_actions: confirmed effective step -> include.
      3. not automatic and actual and chosen invalid (e.g. -1): may have triggered trackers_reset
         in the official server -> fail-closed (do NOT silently drop).
      4. not automatic and not actual: unlogged non-auto frame (could be Ask Event peek=False
         without decision log) -> fail-closed (do NOT silently drop).
    """
    if not advisor_session or target_serial <= 0 or floor <= 0:
        return None, "缺少目标录制会话或帧序号，无法提取楼层前缀。"

    adv_dir = advisor_dir if advisor_dir is not None else review.ADVISOR
    adv_mod = advisor_mod or (review.search_game() if prepared is None else None)
    if adv_mod is None and prepared is None:
        return None, "未找到 SpireAdvisor 安装目录，无法解析录制帧。"

    folder = adv_dir / "frames" / advisor_session
    if run_path is not None or prepared is not None:
        import run_journal
        try:
            journal = prepared.plan if prepared else run_journal.load(review.OUTPUT, review.read_json(run_path))
            meta = journal.frames.get((advisor_session, target_serial))
            if not meta or meta.get("floor") != floor or not journal.active(meta):
                return None, "目标帧不在已核实的本局主线上，无法接手实时推理。"
            entries = prepared.entries.get(advisor_session, ()) if prepared else journal.entries(folder)
            present = {e[1] for e in entries}
            if any(n <= target_serial and n not in present and event.get("floor") == floor
                   for (name, n), event in journal.frames.items() if name == advisor_session):
                return None, "本层存在无法核实的原始推理请求，已关闭本次实时推理。"
        except (OSError, ValueError) as exc:
            return None, str(exc)
    else:
        if not folder.is_dir():
            return None, f"找不到录制帧目录：{advisor_session}。"
        entries = review.frame_files(folder)
    if not entries:
        return None, f"录制帧目录为空：{advisor_session}。"

    backend = prepared.backend if prepared else review.RecordingBackend(adv_mod)
    schema = backend.schema
    vocab = backend.vocab()
    if prepared is None:
        logs = review.picked_actions(adv_dir, [folder])
        decisions = review.recorded_decisions(folder, entries, backend, logs, vocab=vocab)
        raw_by_serial = {ser: path.read_bytes() for path, ser, _, _ in entries if ser <= target_serial}
    else:
        logs, decisions, raw_by_serial = prepared.advisor[advisor_session]
    expected_non_auto_serials = {ser for _, ser, _, auto in entries if not auto and ser <= target_serial}

    # First pass: collect decoded stream up to target_serial and verify target frame itself.
    stream: list[dict[str, Any]] = []
    seen_decoded_serials: set[int] = set()
    target_row: dict[str, Any] | None = None
    for serial, _, automatic, frame, actual, chosen in decisions:
        if serial > target_serial:
            break
        seen_decoded_serials.add(int(serial))
        row_floor = int(frame.gvals[schema.G.TOTAL_FLOOR])
        row_kind = schema.Kind(int(frame.kind)).name
        char_id = int(frame.tables[schema.Table.SEATS][0, schema.SeatCol.CHARACTER_ID])
        row = {
            "serial": int(serial),
            "automatic": bool(automatic),
            "actual": bool(actual),
            "chosen": int(chosen) if isinstance(chosen, int) else -1,
            "n_actions": int(frame.n_actions),
            "floor": row_floor,
            "kind": row_kind,
            "episode_id": int(frame.episode_id),
            "step_id": int(frame.step_id),
            "character": str(vocab.name("character", char_id) or "").upper(),
            "raw": raw_by_serial[serial],
        }
        if serial == target_serial:
            target_row = row
            break
        stream.append(row)

    if target_row is None:
        return None, f"录制会话 {advisor_session} 中找不到目标帧 #{target_serial}（或该帧解码失败）。"
    # The preceding auto peek can anchor a later, unobserved decision only
    # when the caller will verify the entire burst against the replay host.
    if target_row["automatic"] and not (
            burst and target_row["n_actions"] == 1 and target_row["kind"] in ("COMBAT", "CARD_SELECT")):
        return None, f"目标帧 #{target_serial} 为自动跳过帧（-auto），不能作为实时推理交接起点。"
    if target_row["floor"] != floor:
        return None, f"目标帧 #{target_serial} 楼层不匹配（帧为第 {target_row['floor']} 层，预期第 {floor} 层）。"

    # P1-1: Detect any corrupt/undecodable non-auto .bin frame within the floor's serial span.
    floor_start_serial = next(
        (r["serial"] for r in stream if r["episode_id"] == target_row["episode_id"] and r["floor"] == floor),
        target_serial,
    )
    prior_floor_last_serial = max(
        (r["serial"] for r in stream if r["episode_id"] == target_row["episode_id"] and r["floor"] < floor),
        default=-1,
    )
    undecodable = sorted(
        s for s in expected_non_auto_serials
        if s > prior_floor_last_serial and s <= target_serial and s not in seen_decoded_serials
    )
    if undecodable:
        return None, (
            f"第 {floor} 层前序区间存在解码失败的录制帧 #{undecodable[0]}，"
            "无法保证上下文完整，已关闭本次实时推理。"
        )

    target_ep = target_row["episode_id"]
    prefix: list[dict[str, Any]] = []
    seen_steps: dict[int, tuple[str, int]] = {}
    prior_floor_last_step = max(
        (r["step_id"] for r in stream if r["episode_id"] == target_ep and r["floor"] < floor and not r["automatic"] and r["actual"]),
        default=None,
    )

    for row in stream:
        if row["episode_id"] != target_ep or row["floor"] != floor:
            continue
        if row["automatic"]:
            # Category 1: confirmed Auto peek -> skip.
            continue
        if not row["actual"]:
            if row["kind"] == "MAP":
                # Category 2a (confirmed MapPeek): a real committed MAP choice always increments TOTAL_FLOOR.
                # An unlogged MAP frame preceding another frame on the SAME TOTAL_FLOOR can only be a mid-room
                # MapPeek (peek=True), which never advances PublicHistory, CycleBan, or UXGuard.
                continue
            prev_sig = seen_steps.get(row["step_id"])
            if prev_sig is not None and prev_sig == (row["kind"], row["n_actions"]):
                # Category 2b (confirmed post-MapPeek / overlay re-scan): official AdvisorLoop re-encodes
                # the exact same decision (identical step_id, kind, n_actions) with peek=True after closing
                # a map/overlay, without advancing step_id or writing a duplicate decisions entry.
                continue
            # Category 4: unlogged non-auto, non-MAP new step -> fail-closed.
            return None, (
                f"第 {floor} 层前序帧 #{row['serial']}（{row['kind']}）缺少决策日志，"
                "无法唯一确认是否推进服务端上下文，已关闭本次实时推理。"
            )
        if row["chosen"] == -1:
            # Category 3: confirmed inference where official Advisor recorded prev=-1 (unresolved action).
            # Preserve the frame in the prefix so the next step receives prev_action=-1 and triggers the
            # exact same server-side trackers_reset as the live official session.
            pass
        elif not (0 <= row["chosen"] < row["n_actions"]):
            return None, (
                f"第 {floor} 层前序帧 #{row['serial']}（{row['kind']}）动作索引越界（chosen={row['chosen']}, n={row['n_actions']}），"
                "已关闭本次实时推理。"
            )
        if row["step_id"] in seen_steps:
            return None, (
                f"第 {floor} 层前序帧 #{row['serial']} 存在重复 step_id={row['step_id']}，"
                "已关闭本次实时推理。"
            )
        # P1-1: Enforce strict +1 step_id contiguity across effective frames on this floor.
        if prefix and row["step_id"] != prefix[-1]["step_id"] + 1:
            return None, (
                f"第 {floor} 层前序帧 step_id 不连续（#{prefix[-1]['serial']} step={prefix[-1]['step_id']} -> "
                f"#{row['serial']} step={row['step_id']}），疑似缺失录制帧，已关闭本次实时推理。"
            )
        seen_steps[row["step_id"]] = (row["kind"], row["n_actions"])
        prefix.append({
            "serial": row["serial"],
            "step_id": row["step_id"],
            "kind": row["kind"],
            "chosen": row["chosen"],
            "raw": row["raw"],
        })

    # P1-1: Enforce strict +1 step_id contiguity from prior floor boundary -> first prefix frame,
    # and from last prefix frame -> target frame.
    if prior_floor_last_step is not None:
        first_floor_step = prefix[0]["step_id"] if prefix else target_row["step_id"]
        if first_floor_step != prior_floor_last_step + 1:
            return None, (
                f"第 {floor} 层首帧 step_id 与上一层不连续（上一层末步 step={prior_floor_last_step} -> "
                f"本层现存首步 step={first_floor_step}），疑似缺失楼层首帧，已关闭本次实时推理。"
            )
    if prefix and target_row["step_id"] != prefix[-1]["step_id"] + 1:
        return None, (
            f"第 {floor} 层末条前序帧与目标帧 step_id 不连续（#{prefix[-1]['serial']} step={prefix[-1]['step_id']} -> "
            f"目标 #{target_serial} step={target_row['step_id']}），疑似缺失录制帧，已关闭本次实时推理。"
        )

    # P1-1: Reverse-check decisions-*.jsonl for any logged step in this floor's step span missing its .bin frame.
    # Always start from prior_floor_last_step + 1 when available (even when prefix is non-empty!) so missing
    # floor-opening frames are caught even if subsequent frames exist.
    span_lo = (
        prior_floor_last_step + 1
        if prior_floor_last_step is not None
        else (1 if floor == 1 else (prefix[0]["step_id"] if prefix else target_row["step_id"]))
    )
    span_hi = target_row["step_id"]
    if isinstance(logs, dict):
        for key in logs:
            if not (isinstance(key, tuple) and len(key) >= 2):
                continue
            log_game, log_step = key[0], key[1]
            if log_game == advisor_session and isinstance(log_step, int) and span_lo <= log_step < span_hi:
                if log_step not in seen_steps:
                    return None, (
                        f"第 {floor} 层决策日志包含缺失录制帧的 step={log_step}（范围 {span_lo}..{span_hi - 1}），"
                        "已关闭本次实时推理。"
                    )

    frame_vocab_hash, frame_catalog_hash = parse_obs_hashes(target_row["raw"])
    return {
        "character": target_row["character"],
        "episodeId": target_ep,
        "floor": floor,
        "targetSerial": target_serial,
        "targetKind": target_row["kind"],
        "targetAutomatic": target_row["automatic"],
        "vocabHash": frame_vocab_hash,
        "catalogHash": frame_catalog_hash,
        "prefix": prefix,
    }, None


def _norm_char(name: str | None) -> str:
    s = (name or "").strip().upper()
    if "." in s:
        s = s.rsplit(".", 1)[-1]
    return s


def _prefix_digest(items, model, flags):
    # Verify exactly the history we actually armed, including an empty SL prefix.
    digest = hashlib.sha256(json.dumps([model, flags]).encode())
    for item in items:
        digest.update(struct.pack("<Ii", len(item["raw"]), int(item["chosen"])))
        digest.update(item["raw"])
    return digest.hexdigest()


def _practice_tail(history, prefix, episode, hashes, backend):
    """Only completed player actions from this practice, never later original-run actions."""
    if not isinstance(history, list) or not 1 <= len(history) <= 256:
        raise ValueError("缺少连续的练习历史。")
    result = []
    for index, item in enumerate(history, prefix + 1):
        raw = base64.b64decode(item["frame"], validate=True)
        if parse_obs_hashes(raw) != hashes or struct.unpack_from("<II", raw, 20) != (episode, index):
            raise ValueError("练习画面的词表、对局或步骤不一致。")
        chosen = item["chosen"]
        if type(chosen) is not int or not 0 <= chosen < backend.decode(raw).n_actions:
            raise ValueError("练习动作不在当时可用的选项中。")
        result.append(dict(raw=raw, chosen=chosen))
    return result


def rebuild_advisor_context(
    *,
    host: str,
    port: int,
    practice_game: str,
    live_episode: int,
    character: str = "",
    advisor_session: str = "",
    floor: int = 0,
    target_serial: int = 0,
    run_path: Path | None = None,
    target_seq: int = 0,
    attempt_id: str = "",
    zero_prefix: bool = False,
    recovery: dict | None = None,
    timeout_sec: float = 30.0,
    advisor_dir: Path | None = None,
    advisor_mod: Path | None = None,
    client_factory: Any = None,
) -> dict[str, Any]:
    """Verify server model identity, reset isolated practiceGame, and replay remapped floor prefix."""
    t0 = time.perf_counter()
    deadline = time.monotonic() + max(1.0, float(timeout_sec))

    if not practice_game or not practice_game.startswith("practice-"):
        return {"ok": False, "error": f"非法练习槽位名称：{practice_game!r}。"}
    if live_episode < 0:
        return {"ok": False, "error": f"非法 liveEpisodeId：{live_episode}。"}

    expected_char = _norm_char(character)
    prefix_items: list[dict[str, Any]] = []
    target_body_sha = ""
    if (target_seq or attempt_id) and (zero_prefix or target_seq <= 0 or not attempt_id or not run_path):
        return {"ok": False, "error": "缺少连续操作的对局或动作信息，无法恢复推理。"}
    frame_vocab_hash: int | None = None
    frame_catalog_hash: int | None = None

    if not zero_prefix:
        extracted, err = extract_floor_prefix(
            advisor_session,
            floor,
            target_serial,
            advisor_dir=advisor_dir,
            advisor_mod=advisor_mod,
            burst=bool(target_seq),
            run_path=run_path if advisor_dir is None else None,
        )
        if err or extracted is None:
            return {"ok": False, "error": err or "前缀提取失败。"}
        if expected_char and extracted["character"] and _norm_char(extracted["character"]) != expected_char:
            return {
                "ok": False,
                "error": f"目标帧角色（{extracted['character']}）与对局角色（{expected_char}）不一致。",
            }
        if not expected_char:
            expected_char = _norm_char(extracted["character"])
        frame_vocab_hash = _parse_u32_hash(extracted.get("vocabHash"))
        frame_catalog_hash = _parse_u32_hash(extracted.get("catalogHash"))
        prefix_items = extracted["prefix"]

    if not expected_char:
        return {"ok": False, "error": "缺少练习对局角色信息，拒绝向共享推理服务发送请求。"}

    factory = client_factory if client_factory is not None else AdvisorTcpClient
    req_id = 1
    slot_touched = False
    try:
        with factory(host=host, port=port, timeout=min(5.0, max(1.0, deadline - time.monotonic()))) as cli:
            # 1. hello: verify loaded model character & schema hashes before touching any game state.
            # Policy note: PracticeSandbox enforces that practice can only be launched from Main Menu
            # (no active official run), so when selection_mode == "auto", switching to the practice
            # character via select_model("auto", character=...) is permitted by explicit product decision;
            # when selection_mode == "manual", mismatched characters are strictly rejected.
            hello = cli.call({"op": "hello", "id": req_id})
            req_id += 1
            if not hello.get("ok"):
                return {"ok": False, "error": f"推理服务 hello 失败：{hello.get('error') or 'unknown'}"}

            srv_char = _norm_char(hello.get("model_character"))
            sel_mode = str(hello.get("selection_mode") or "").strip().lower()
            model_file = str(hello.get("model_file") or "")
            reset_flags = hello.get("reset_flags")
            vocab_hash = hello.get("vocab_hash")
            catalog_hash = hello.get("catalog_hash")

            if not srv_char or srv_char != expected_char:
                if sel_mode == "auto" and recovery is None:
                    sw_resp = cli.call({
                        "op": "select_model",
                        "id": req_id,
                        "model": "auto",
                        "character": expected_char,
                    })
                    req_id += 1
                    if not sw_resp.get("ok"):
                        return {
                            "ok": False,
                            "error": f"自动切换 {expected_char} 模型失败：{sw_resp.get('error') or 'unknown'}",
                        }
                    srv_char = _norm_char(sw_resp.get("model_character"))
                    model_file = str(sw_resp.get("model_file") or "")
                    reset_flags = sw_resp.get("reset_flags", reset_flags)
                    vocab_hash = sw_resp.get("vocab_hash", vocab_hash)
                    catalog_hash = sw_resp.get("catalog_hash", catalog_hash)

                if not srv_char or srv_char != expected_char:
                    return {
                        "ok": False,
                        "error": (
                            f"推理服务当前加载模型为 {srv_char or '未知'}（{model_file or '未加载'}，模式={sel_mode or '未知'}），"
                            f"与练习角色 {expected_char} 不一致，已关闭本次实时推理。"
                        ),
                    }

            # P1-2B: Verify server vocab_hash / catalog_hash match recorded target frame when both present.
            srv_vocab = _parse_u32_hash(vocab_hash)
            srv_catalog = _parse_u32_hash(catalog_hash)
            if frame_vocab_hash and srv_vocab and frame_vocab_hash != srv_vocab:
                return {
                    "ok": False,
                    "error": f"词表哈希不一致（帧=0x{frame_vocab_hash:08X}，服务=0x{srv_vocab:08X}），已关闭本次实时推理。",
                }
            if frame_catalog_hash and srv_catalog and frame_catalog_hash != srv_catalog:
                return {
                    "ok": False,
                    "error": f"目录哈希不一致（帧=0x{frame_catalog_hash:08X}，服务=0x{srv_catalog:08X}），已关闭本次实时推理。",
                }

            if target_seq:
                # A scan before a burst or immediately after an unobserved
                # opening is a boundary only. The host verifies its direction.
                from practice_burst import verified_prefix
                try:
                    tail, target_body_sha = verified_prefix(
                        run_path, floor, advisor_session, target_serial, target_seq, attempt_id, int(reset_flags)
                    )
                except (OSError, RuntimeError, TypeError, ValueError, IndexError, KeyError) as exc:
                    return {"ok": False, "error": f"无法核实连续操作的推理历史：{exc}"}
                # An unobserved first action has no preceding combat inputs.
                # Its live body is checked even when the prefix is empty.
                if not target_body_sha or (not tail and target_seq != 1 and not extracted.get("targetAutomatic")):
                    return {"ok": False, "error": "缺少连续操作的推理画面。"}
                if any(parse_obs_hashes(item["raw"]) != (frame_vocab_hash, frame_catalog_hash) for item in tail):
                    return {"ok": False, "error": "补算画面与录制使用的词表或目录不一致。"}
                prefix_items = prefix_items + tail

            digest = _prefix_digest(prefix_items, model_file, reset_flags)
            if recovery is not None:
                if (not model_file or recovery.get("prefix") != digest or not srv_vocab or not srv_catalog):
                    return {"ok": False, "error": "原始练习历史或模型无法核实，已暂停实时建议。"}
                backend = review.RecordingBackend(advisor_mod or review.search_game())
                prefix_items += _practice_tail(recovery["history"], len(prefix_items), live_episode,
                                               (srv_vocab, srv_catalog), backend)

            # 2. reset isolated practiceGame slot
            slot_touched = True
            reset_resp = cli.call({"op": "reset", "id": req_id, "game": practice_game})
            req_id += 1
            if not reset_resp.get("ok"):
                return {"ok": False, "error": f"重置练习推理槽位失败：{reset_resp.get('error') or 'unknown'}"}

            # 3. sequential remapped prefix replay (step_id = 1 .. k)
            prev_action = -1
            prev_step_id: int | None = None
            for idx, item in enumerate(prefix_items, start=1):
                remaining = deadline - time.monotonic()
                if remaining <= 0.2:
                    try:
                        cli.call({"op": "reset", "id": req_id, "game": practice_game})
                    except Exception:
                        pass
                    return {"ok": False, "error": f"推理上下文重建超时（已完成 {idx - 1}/{len(prefix_items)} 步）。"}
                if hasattr(cli, "set_timeout"):
                    cli.set_timeout(min(15.0, remaining))

                remapped = remap_obs_header(item["raw"], live_episode, idx)
                hdr: dict[str, Any] = {
                    "op": "infer",
                    "id": req_id,
                    "game": practice_game,
                    "peek": False,
                    "prev_action": prev_action,
                }
                if prev_step_id is not None:
                    hdr["prev_step_id"] = prev_step_id
                resp = cli.call(hdr, remapped)
                req_id += 1

                if not resp.get("ok"):
                    try:
                        cli.call({"op": "reset", "id": req_id, "game": practice_game})
                    except Exception:
                        pass
                    return {
                        "ok": False,
                        "error": f"前缀第 {idx}/{len(prefix_items)} 步推理失败：{resp.get('error') or 'unknown'}",
                    }

                resp_model = str(resp.get("model_file") or "")
                if model_file and resp_model and resp_model != model_file:
                    try:
                        cli.call({"op": "reset", "id": req_id, "game": practice_game})
                    except Exception:
                        pass
                    return {
                        "ok": False,
                        "error": f"前缀重放期间服务端模型发生变化（{model_file} -> {resp_model}），已中止重建。",
                    }

                # When prev_action == -1 (Category 3 unresolved prior action), server-side trackers_reset=True
                # is expected official behavior; only treat trackers_reset as unexpected when prev_action >= 0.
                if idx > 1 and prev_action >= 0 and resp.get("trackers_reset"):
                    try:
                        cli.call({"op": "reset", "id": req_id, "game": practice_game})
                    except Exception:
                        pass
                    return {
                        "ok": False,
                        "error": f"前缀第 {idx}/{len(prefix_items)} 步发生非预期 trackers_reset，已中止重建。",
                    }

                prev_action = int(item["chosen"])
                prev_step_id = idx

            elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 1)
            return {
                "ok": True,
                "error": "",
                "practiceGame": practice_game,
                "liveEpisode": live_episode,
                "prefixCount": len(prefix_items),
                "prefixDigest": digest,
                "targetBodySha": target_body_sha,
                "lastAction": prev_action,
                "lastStepId": prev_step_id if prev_step_id is not None else 0,
                "modelFile": model_file,
                "modelCharacter": srv_char,
                "resetFlags": reset_flags,
                "vocabHash": vocab_hash,
                "catalogHash": catalog_hash,
                "elapsedMs": elapsed_ms,
            }
    except Exception as exc:
        if slot_touched:
            try:
                reset_practice_game(
                    host=host, port=port, practice_game=practice_game, timeout_sec=1.5, client_factory=factory
                )
            except Exception:
                pass
        return {"ok": False, "error": f"连接或重放官方推理服务失败：{exc}"}


def reset_practice_game(
    *,
    host: str,
    port: int,
    practice_game: str,
    timeout_sec: float = 3.0,
    client_factory: Any = None,
) -> dict[str, Any]:
    """Reset/delete an isolated practiceGame slot on the official Advisor server."""
    if not practice_game or not practice_game.startswith("practice-"):
        return {"ok": False, "error": f"非法练习槽位名称：{practice_game!r}。"}
    factory = client_factory if client_factory is not None else AdvisorTcpClient
    try:
        with factory(host=host, port=port, timeout=max(0.5, float(timeout_sec))) as cli:
            resp = cli.call({"op": "reset", "id": 1, "game": practice_game})
            return {"ok": bool(resp.get("ok")), "error": str(resp.get("error") or "")}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}
