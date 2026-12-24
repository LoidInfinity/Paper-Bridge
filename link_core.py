"""One user's client and campus queue. No inbound service, shell commands or transferable settings."""

import re
import sys
import tempfile
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

import diagnostics
import paper_versions as editions
import quarantine
from attachments import CAP, MAX_FILES, inspect_file
from inbound import InboundError
from link_details import has_pdf_candidate, make_details, validate_details
from link_payload import check_result, export_result
from link_wire import (
    ID,
    MAX_AGE,
    Mailbox,
    broken_link,
    canonical,
    read_limited,
    safe_sub,
    separate,
    validate_job,
)
from paperbridge import (
    STATUS,
    Collector,
    inspect_pdf,
    record,
    save,
    sha,
    slug,
    write_json,
)
from sources import LIMIT, Problem, parse_input

NOTICES = {
    "pong": "双向连通",
    "stop": "校内任务已中断，未自动重试",
    "error": "校内处理失败，请在校内查看记录",
}
STAGES = {
    "new": "待发出",
    "sent": "等待校内接收",
    "seen": "校内已接收",
    "running": "正在获取",
    "sending": "正在回传",
    "waiting": "文件同步中",
    "done": "已回执",
    "paused": "已中断",
    "expired": "任务过期",
    "quarantined": "安全拦截",
}


def check_content(library, data, name, meta, *, doi=""):
    """Check even authenticated parts. A digest proves equality, not file safety."""
    if not data.startswith(b"%PDF-"):
        quarantine.guard(library, data, name)
    try:

        def read_pdf(buf, si):
            return inspect_pdf(buf, doi if name == "main.pdf" else "", si=si)

        info = inspect_file(data, name, {}, read_pdf)
        if name == "main.pdf" and info.get("pages") != meta.get("pages"):
            quarantine.isolate(library, data, "pdf_invalid")
        return info
    except quarantine.Quarantined as exc:
        if exc.saved:
            raise
        quarantine.isolate(library, data, exc.reason)
    except (Problem, ValueError, OverflowError, RuntimeError):
        quarantine.isolate(library, data, "pdf_invalid" if name.endswith(".pdf") else "file_type")


def job_of(row):
    return {k: row[k] for k in ("id", "when", "item")}


def folder_of(item):
    return slug(parse_input(item)[0])


@contextmanager
def lock_worker(root):
    """One active consumer per campus library, including across process restarts."""
    import msvcrt

    with (root / ".pblink.lock").open("a+b") as lock:
        lock.seek(0)
        try:
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError as exc:
            raise RuntimeError("已有校内端正在处理这个文献库") from exc
        try:
            yield
        finally:
            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)


def describe(manifest, count, details=None):
    if manifest.get("state") == "review" and not (details or {}).get("targeted"):
        review = "校内候选 PDF 待核验" if has_pdf_candidate(details) else "校内待核对"
        return review + (f" · 仅回传 {count} 份附件" if count else " · 未回传正文")
    state = STATUS.get(manifest.get("state"), "已反馈")
    reason = str(manifest.get("reason") or "")[:180]
    result = reason if reason.startswith(state) else f"{state} · {reason}"
    if count:
        return f"{result} · {count} 个文件"
    return result if manifest["files"] else f"{result} · 仅清单"


def progress(files, ready):
    sizes = [x["bytes"] for _, x in sorted(files.items())]
    return {
        "total": len(sizes),
        "ready": ready,
        "bytes": sum(sizes),
        "ready_bytes": sum(sizes[:ready]),
    }


def matches_revision(packet, job, rev):
    return (
        isinstance(packet, dict)
        and packet.get("job") == job
        and type(packet.get("rev")) is int
        and packet["rev"] == rev
    )


def transfer_plan(mail, base, job, rev):
    """A plan is a progress hint only. Never use it as a filename or integrity check."""
    data = mail.receive(base + ".plan", 4096)
    if not matches_revision(data, job, rev):
        raise ValueError("传输预告不匹配")
    sizes = data.get("sizes")
    if (
        not isinstance(sizes, list)
        or not 1 <= len(sizes) <= MAX_FILES + 1
        or any(type(x) is not int or not 0 < x <= LIMIT for x in sizes)
        or sum(sizes) > CAP + LIMIT
    ):
        raise ValueError("传输预告超限")
    return sizes


class Bridge:
    def __init__(
        self,
        role,
        exchange,
        home,
        library,
        key,
        *,
        share=False,
        oa=False,
        stop=lambda: False,
        log=lambda msg: None,
        changed=lambda row: None,
    ):
        if role not in ("client", "campus"):
            raise ValueError("请选择本机角色")
        self.role = role
        self.home = Path(home).resolve()
        self.library = Path(library).resolve()
        program = (
            Path(sys.executable if getattr(sys, "frozen", False) else __file__).resolve().parent
        )
        separate(Path(exchange), self.home, self.library)
        if program.is_relative_to(Path(exchange).resolve()):
            raise ValueError("请将程序放在交换目录以外，避免同步程序及配置")
        self.home.mkdir(parents=True, exist_ok=True)
        self.library.mkdir(parents=True, exist_ok=True)
        self.mail = Mailbox(exchange, key)
        self.jobs = safe_sub(self.home, role + "-" + self.mail.tag)
        self.share = share
        self.oa = oa
        self.stop = stop
        self.log = log
        self.changed = changed
        self.bad = set()

    def path(self, jid):
        if not ID.fullmatch(jid):
            raise ValueError("编号错误")
        p = self.jobs / (jid + ".json")
        if broken_link(p):
            raise ValueError("任务文件不可为链接")
        return p

    def store(self, row, stage, **updates):
        row.setdefault("local_root", str(self.library))
        if (
            row.get("stage") == stage
            and all(row.get(k) == v for k, v in updates.items())
            and self.path(row["id"]).exists()
        ):
            return
        row.update(stage=stage, **updates)
        row["updated_at"] = int(time.time())
        write_json(self.path(row["id"]), row)
        transfer = row.get("transfer") or {}
        diagnostics.emit(
            self.home,
            self.role,
            "stage",
            job=row["id"],
            code=stage,
            rev=row["rev"],
            files=transfer.get("ready", 0),
            size=transfer.get("ready_bytes", 0),
            ms=max(0, row["updated_at"] - row["when"]) * 1000,
            warning=bool(row.get("issue") or stage in ("quarantined", "expired")),
        )
        if stage == "done" and "result" in updates and row.get("result"):
            result = row["result"]
            issues = (row.get("details") or {}).get("issues") or []
            code = result["state"] if result.get("main") or not issues else issues[0]
            diagnostics.emit(
                self.home,
                self.role,
                "paper",
                job=row["id"],
                code=code,
                rev=row["rev"],
                pages=result.get("main", {}).get("pages", 0),
                files=transfer.get("ready", 0),
                warning=bool(row.get("excluded")),
            )
        self.changed(dict(row))

    def rows(self):
        jobs = []
        for p in self.jobs.glob("*.json"):
            if ID.fullmatch(p.stem) and not broken_link(p):
                row = record(p)
                if row.get("id") == p.stem and row.get("stage") in STAGES:
                    jobs.append(row)
        return sorted(jobs, key=lambda x: (x["when"], x["id"]), reverse=True)

    def submit(self, items=None):
        if self.role != "client":
            raise ValueError("请在发起端提交")
        tasks = (
            ["ping"]
            if items is None
            else list(
                dict.fromkeys(
                    canonical(x) for x in items if x.strip() and not x.lstrip().startswith("#")
                )
            )
        )
        if not tasks or len(tasks) > 25:
            raise ValueError("每批可提交 1–25 个 DOI 或指定附件")
        ids = []
        active = {
            j["item"]: j
            for j in self.rows()
            if j["stage"] in ("new", "sent", "seen", "waiting")
            and j["when"] >= time.time() - MAX_AGE
        }
        for item in tasks:
            if item != "ping" and item in active:
                ids.append(active[item]["id"])
                continue
            row = {"id": uuid.uuid4().hex, "item": item, "when": int(time.time()), "rev": 0}
            self.store(row, "new")
            self.send(row)
            ids.append(row["id"])
        return ids

    def send(self, row):
        self.mail.send(row["id"] + ".ask", job_of(row))
        self.store(row, "sent")

    def report_once(self, identifier, exc):
        if identifier not in self.bad:
            code = getattr(exc, "code", type(exc).__name__)
            diagnostics.emit(
                self.home, self.role, "invalid", job=identifier[:8], code=code, warning=True
            )
            self.log(f"警告 · {identifier[:8]} · 暂未处理，等待同步或检查配对与权限（{code}）")
            self.bad.add(identifier)

    def block_packet(self, name, exc):
        """Preserve the encrypted envelope privately, never copy its contents into a row."""
        if ("blocked", name) in self.bad:
            return
        self.bad.add(("blocked", name))
        try:
            data = read_limited(self.mail.path(name), 512 * 1024 + 32)
            quarantine.isolate(self.home, data, "packet")
        except (OSError, ValueError, quarantine.Quarantined):
            pass
        self.warn(name[:8], exc.code)

    def warn(self, job, code):
        diagnostics.emit(self.home, self.role, "blocked", job=job, code=code, warning=True)
        self.log(f"安全警告 · {job[:8]} · 已拦截可疑内容，详情见警告与日志。")

    def tick(self):
        if self.role == "client":
            self.collect()
        else:
            with lock_worker(self.library):
                self.work()

    def work(self):
        names = self.mail.names()
        # Persist the claim before network I/O. An interrupted download must not be replayed.
        for row in self.rows():
            if self.stop():
                return
            if row["stage"] == "done" and row.get("receipt") and not row.get("confirmed_at"):
                ack = f"{row['id']}.r{row['rev']:04d}.ack"
                if ack in names:
                    try:
                        packet = self.mail.receive(ack, 4096)
                        if (
                            matches_revision(packet, job_of(row), row["rev"])
                            and set(packet) == {"receipt", "rev", "job"}
                            and packet["receipt"] == row["receipt"]
                        ):
                            self.store(row, "done", confirmed_at=int(time.time()))
                    except (ValueError, OSError) as exc:
                        self.report_once(ack, exc)
            if row["stage"] in ("running", "sending"):
                if (
                    row["stage"] == "running"
                    or Path(row.get("local_root", self.library)) != self.library
                ):
                    self.offer(row, notice="stop")
                else:
                    self.deliver(row)
                return
        tasks = []
        for name in sorted(names):
            if (
                not name.endswith(".ask")
                or ("blocked", name) in self.bad
                or self.path(name[:32]).exists()
            ):
                continue
            try:
                request = self.mail.receive(name, 4096)
                validate_job(request, name[:32])
                tasks.append(request)
            except InboundError as exc:
                if exc.dangerous:
                    self.block_packet(name, exc)
                else:
                    self.report_once(name, exc)
            except (ValueError, TypeError, OSError) as exc:
                self.report_once(name, exc)
        if not tasks or self.stop():
            return
        row = min(tasks, key=lambda j: (j["item"] != "ping", j["when"], j["id"]))
        self.store(row, "running", rev=0)
        self.mail.send(row["id"] + ".seen", job_of(row))
        if row["item"] == "ping":
            self.offer(row, notice="pong")
            return
        self.log("校内端开始处理 " + row["id"][:8])

        def on_log(line):
            if line.startswith(("复用已核验文件", "复用指定附件")):
                row["cached"] = True

        try:
            dest = self.library / folder_of(row["item"])
            if broken_link(dest) or dest.resolve().parent != self.library:
                raise ValueError("请检查本地文献库目录")
            result = Collector(
                self.library,
                si=True,
                oa=self.oa,
                stop=self.stop,
                log=on_log,
                browser=True,
            ).run([row["item"]])
        except Exception as exc:
            self.log("校内获取异常 · " + type(exc).__name__)
            self.offer(row, notice="error")
            return
        if not result:
            self.offer(row, notice="stop")
        else:
            self.offer(row, recording=result[0])

    def offer(self, row, recording=None, notice="", manual=False, resend=False):
        """Save a local, sanitized outbox. A sync failure never triggers a new download."""
        manifest = None
        alert = None
        if recording and (
            recording.get("security_warning") or recording.get("state") == "quarantine"
        ):
            alert = recording.get("risk") or "unsafe"
            if not isinstance(alert, str) or alert not in quarantine.REASONS:
                alert = "unsafe"
            recording, notice = None, "error"
        if recording is not None:
            try:
                manifest, paths = export_result(
                    self.library, row["item"], recording, files=self.share, allow_manual=manual
                )
                if set(check_result(row["item"], manifest)) != set(paths):
                    raise ValueError("文件与清单不一致")
            except InboundError as exc:
                if exc.dangerous:
                    alert = "metadata"
                elif manual:
                    raise
                self.report_once(row["id"], exc)
                manifest, notice = None, "error"
            except (ValueError, OSError, TypeError, KeyError) as exc:
                self.log("校内文件核对未通过 · " + str(exc)[:160])
                if manual:
                    raise
                manifest = None
                notice = "error"
        details = None
        excluded = recording.get("excluded") if manifest and recording else None
        if not isinstance(excluded, str) or excluded not in quarantine.REASONS:
            excluded = None
        if manifest is not None:
            try:
                details = make_details(
                    recording,
                    manifest,
                    oa=self.oa,
                    cache=resend or row.get("cached", False),
                    manual=resend,
                    request=row["item"],
                )
            except (TypeError, KeyError, ValueError, AttributeError):
                self.log("无法生成来源说明，继续发送已核对的清单及获准文件。")
        # Additional local observations never extend the strict wire schema.
        row["publication"] = None
        row["supplement_pages"] = None
        if manifest and recording:
            if manifest.get("main"):
                row["publication"] = recording["main"].get("publication")
            included = {i["sha256"] for i in manifest["supplements"]}
            pages = [
                s.get("pages")
                for s in recording.get("supplements", [])
                if s.get("sha256") in included and s.get("file", "").endswith(".pdf")
            ]
            if pages and all(type(n) is int for n in pages):
                row["supplement_pages"] = sum(pages)
        self.store(
            row,
            "sending",
            outbox={
                "result": manifest,
                "notice": notice,
                "details": details,
                "receipt": None if alert else uuid.uuid4().hex,
                **({"alert": alert} if alert else {}),
                **({"excluded": excluded} if excluded else {}),
            },
            confirmed_at=None,
            transfer=None,
            summary="",
            result=None,
            details=None,
        )
        self.deliver(row, manual=manual)

    def deliver(self, row, manual=False):
        packet = row["outbox"]
        manifest = packet["result"]
        files = check_result(row["item"], manifest) if manifest is not None else {}
        rev = row["rev"] + 1
        base = row["id"] + f".r{rev:04d}"
        try:
            if files and (not self.share or (row.get("manual_pending") and not manual)):
                raise ValueError("上次回传未完成，请再次明确选择回传范围")
            if files:
                self.mail.send(
                    base + ".plan",
                    {
                        "job": job_of(row),
                        "rev": rev,
                        "sizes": [x["bytes"] for _, x in sorted(files.items())],
                    },
                )
                self.store(row, "sending", transfer=progress(files, 0))
            for n, (name, meta) in enumerate(sorted(files.items())):
                if self.stop():
                    return
                directory = self.library / folder_of(row["item"])
                if broken_link(directory) or directory.resolve().parent != self.library:
                    raise ValueError("文献目录不能是链接")
                path = directory / name
                try:
                    if path.stat().st_nlink > 1:
                        raise ValueError("跳过硬链接")
                    data = read_limited(path, meta["bytes"])
                except FileNotFoundError as exc:
                    raise ValueError("本地文献缺失") from exc
                if len(data) != meta["bytes"] or sha(data) != meta["sha256"]:
                    raise ValueError("文件内容已变更")
                check_content(self.library, data, name, meta)
                self.mail.put(base + f".{n:03d}", data)
                del data
                self.store(row, "sending", transfer=progress(files, n + 1))
        except quarantine.Quarantined as exc:
            packet = {"result": None, "notice": "error", "alert": exc.reason}
            files, manifest = {}, None
        except ValueError as exc:
            self.log(str(exc))
            packet = {"result": None, "notice": "error", "receipt": uuid.uuid4().hex}
            files = {}
            manifest = None
        self.mail.send(base, {"job": job_of(row), "rev": rev, **packet})
        if packet.get("alert"):
            self.block_job(row, rev, packet["alert"])
            return
        if packet.get("excluded"):
            self.warn(row["id"], packet["excluded"])
        text = (
            NOTICES[packet["notice"]]
            if packet["notice"]
            else describe(manifest, len(files), packet.get("details"))
        )
        row.pop("outbox", None)
        row.pop("manual_pending", None)
        self.store(
            row,
            "done",
            rev=rev,
            summary=text,
            finished_at=int(time.time()),
            result=manifest,
            publication=row.get("publication") if manifest else None,
            supplement_pages=row.get("supplement_pages") if manifest else None,
            details=packet.get("details"),
            receipt=packet.get("receipt"),
            excluded=packet.get("excluded"),
            transfer=progress(files, len(files)),
        )
        self.log(row["id"][:8] + " · " + text)

    def block_job(self, row, rev, code):
        self.warn(row["id"], code)
        row.pop("outbox", None)
        row.pop("manual_pending", None)
        message = "安全拦截 · " + quarantine.REASONS.get(code, "内容存在风险")
        self.store(
            row,
            "quarantined",
            rev=rev,
            summary=message,
            issue=message,
            risk=code,
            dest="",
            result=None,
            details=None,
            transfer=None,
            finished_at=int(time.time()),
            ack_pending=None,
            receipt=None,
        )

    def resend(self, jid, manual=False):
        if self.role != "campus":
            raise ValueError("只有校内端能补发")
        with lock_worker(self.library):
            row = record(self.path(jid))
            if row.get("stage") != "done" or row["item"] == "ping" or row["id"] != jid:
                raise ValueError("请选择已处理的论文任务")
            if Path(row.get("local_root", self.library)) != self.library:
                raise ValueError("请先切换回原任务对应的校内文献库")
            canonical(row["item"])
            directory = self.library / folder_of(row["item"])
            if broken_link(directory) or broken_link(directory / "metadata.json"):
                raise ValueError("库记录不能是链接")
            recording = record(directory / "metadata.json")
            if not recording:
                raise ValueError("未找到该 DOI 的本地记录，请先在 PaperBridge 中导入")
            row["manual_pending"] = manual
            self.offer(row, recording=recording, manual=manual, resend=True)

    def acknowledge(self, row):
        """Retry the small receipt independently of the already committed local files."""
        if not row.get("ack_pending"):
            return
        base = f"{row['id']}.r{row['rev']:04d}"
        try:
            self.mail.send(
                base + ".ack",
                {"job": job_of(row), "rev": row["rev"], "receipt": row["ack_pending"]},
            )
            self.store(row, "done", ack_pending=None)
        except (OSError, ValueError) as exc:
            self.report_once(base + ".ack", exc)

    def track(self, base, sizes):
        arrived = []
        for n, size in enumerate(sizes):
            part = self.mail.path(base + f".{n:03d}")
            if part.is_file() and part.stat().st_size == size + 32:
                arrived.append(size)
        return {
            "total": len(sizes),
            "ready": len(arrived),
            "ready_bytes": sum(arrived),
            "bytes": sum(sizes),
        }

    def collect(self):
        names = self.mail.names()
        latest = {}
        plans = {}
        for name in names:
            if re.fullmatch("[0-9a-f]{32}\\.r[0-9]{4}", name):
                latest.setdefault(name[:32], []).append(int(name[-4:]))
            elif name.endswith(".plan"):
                plans[name[:32]] = max(plans.get(name[:32], 0), int(name[34:38]))
        for row in self.rows():
            if self.stop():
                return
            jid = row["id"]
            try:
                if row.get("ack_pending"):
                    self.acknowledge(row)
                if (
                    row["stage"] in ("new", "sent", "seen", "waiting")
                    and row["when"] < time.time() - MAX_AGE
                ):
                    self.store(row, "expired")
                elif row["stage"] == "new":
                    self.send(row)
                if row["stage"] == "sent" and jid + ".seen" in names:
                    try:
                        if self.mail.receive(jid + ".seen", 4096) == job_of(row):
                            self.store(row, "seen", seen_at=int(time.time()))
                    except (ValueError, OSError) as exc:
                        self.report_once(jid + ".seen", exc)
                pending_rev = plans.get(jid, 0)
                if (
                    pending_rev > row["rev"]
                    and row["stage"] in ("seen", "sent")
                    and pending_rev not in latest.get(jid, ())
                ):
                    base = jid + f".r{pending_rev:04d}"
                    try:
                        sizes = transfer_plan(self.mail, base, job_of(row), pending_rev)
                        self.store(row, "seen", transfer=self.track(base, sizes))
                    except (ValueError, OSError) as exc:
                        self.report_once(base + ".plan", exc)
                for rev in sorted(latest.get(jid, ()), reverse=True):
                    if rev <= row["rev"]:
                        break
                    try:
                        self.accept(row, rev)
                        break
                    except FileNotFoundError:
                        if row["stage"] != "expired":
                            self.store(row, "waiting")
                        break
                    except quarantine.Quarantined as exc:
                        self.block_job(row, rev, exc.reason)
                        break
                    except InboundError as exc:
                        if exc.dangerous:
                            self.block_packet(jid + f".r{rev:04d}", exc)
                            self.block_job(row, rev, "packet")
                            break
                        if row["stage"] != "expired":
                            self.store(row, "waiting", issue="回执格式未通过检查，等待同步或补发。")
                        self.report_once(jid + str(rev), exc)
                    except (ValueError, TypeError, KeyError) as exc:
                        if row["stage"] != "expired":
                            self.store(
                                row,
                                "waiting",
                                issue="回执或文件校验未通过，请等待同步或请校内端补发。",
                            )
                        self.report_once(jid + str(rev), exc)
            except (ValueError, TypeError, OSError) as exc:
                self.report_once(jid, exc)

    def accept(self, row, rev):
        base = row["id"] + f".r{rev:04d}"
        packet = self.mail.receive(base)
        if not matches_revision(packet, job_of(row), rev):
            raise ValueError("回执不匹配")
        notice = packet["notice"]
        manifest = packet["result"]
        if packet.get("alert") and row["item"] != "ping":
            self.block_job(row, rev, packet["alert"])
            return
        receipt = packet.get("receipt")
        if receipt is not None and (not isinstance(receipt, str) or not ID.fullmatch(receipt)):
            raise ValueError("签收标识无效")
        details = packet.get("details")
        if details is not None:
            details = validate_details(details)
        files = {}
        dest_name = ""
        publication = None
        supplement_pages = 0

        def inspect_received(data, name, meta):
            nonlocal publication, supplement_pages
            checked = check_content(self.library, data, name, meta, doi=manifest["doi"])
            if name == "main.pdf":
                # Only the bounded, validated domain is available across the bridge.
                origin = (details or {}).get("domain", "unknown")
                publication = editions.classify(
                    checked.get("signals", {}),
                    "https://" + origin,
                    expected=(details or {}).get("expected_pages") or 0,
                )
            else:
                supplement_pages += checked.get("pages", 0)

        if notice:
            if (
                manifest is not None
                or notice not in NOTICES
                or ((row["item"] == "ping") != (notice == "pong"))
            ):
                raise ValueError("回执类型错误")
            text = NOTICES[notice]
        else:
            if row["item"] == "ping":
                raise ValueError("探针不能接收论文")
            files = check_result(row["item"], manifest)
            # Responses and content may be synced in either order. Never publish partial results.
            arrived = self.track(base, [x["bytes"] for _, x in sorted(files.items())])
            if arrived["ready"] != len(files):
                if row["stage"] != "expired":
                    self.store(row, "waiting", transfer=arrived, issue="")
                return
            dest_name = folder_of(row["item"]) + "-" + base
            dest = self.library / dest_name
            if broken_link(dest) or dest.resolve().parent != self.library:
                raise ValueError("无效的收件目录")
            if not dest.exists():
                with tempfile.TemporaryDirectory(dir=self.library, prefix=".receiving-") as tmp:
                    staging = Path(tmp)
                    for n, (name, meta) in enumerate(sorted(files.items())):
                        if self.stop():
                            return
                        data = self.mail.get(base + f".{n:03d}", meta["bytes"])
                        if sha(data) != meta["sha256"] or len(data) != meta["bytes"]:
                            raise ValueError("收件内容校验未通过")
                        inspect_received(data, name, meta)
                        save(staging / name, data)
                        del data
                    write_json(staging / "metadata.json", manifest)
                    staging.rename(dest)
            else:
                if (
                    broken_link(dest / "metadata.json")
                    or record(dest / "metadata.json") != manifest
                ):
                    raise ValueError("本地已存在其他同名内容，未覆盖")
                for name, meta in files.items():
                    data = read_limited(dest / name, meta["bytes"])
                    if (dest / name).stat().st_nlink != 1 or sha(data) != meta["sha256"]:
                        raise ValueError("本地已存在其他同名内容，未覆盖")
                    inspect_received(data, name, meta)
            text = describe(manifest, len(files), details)
        if packet.get("excluded"):
            self.warn(row["id"], packet["excluded"])
        self.store(
            row,
            "done",
            rev=rev,
            summary=text,
            dest=dest_name,
            local_root=str(self.library),
            result=manifest,
            details=details,
            publication=publication,
            supplement_pages=supplement_pages or None,
            transfer=progress(files, len(files)),
            finished_at=int(time.time()),
            ack_pending=receipt,
            issue="",
            risk=None,
            excluded=packet.get("excluded"),
        )
        self.acknowledge(row)
        self.log(row["id"][:8] + " · " + text)
