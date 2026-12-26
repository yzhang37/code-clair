"""AI 审核代码时要列文件、读文件、搜索、对照改动前后，都由这个文件来查。

它只查审核开始时保存下来的那份代码，所以用户中途改了文件，也不影响正在进行的审核；它也只查清单上的文件，清单以外的 AI 看不到。
Codex 和 Claude 通过 context_server.py 用它，Pi 通过 agents/pi_context_guard.mjs 用它。
那份代码由 review_snapshot.py 事先保存好；这里负责写清单和查，不去读用户的项目，也不运行里面的任何东西。
"""

from __future__ import annotations

from array import array
from collections import OrderedDict
from contextlib import contextmanager
from difflib import SequenceMatcher
import hashlib
import json
import os
from pathlib import Path, PureWindowsPath
import re
import stat
import sys
import tempfile
from threading import RLock

from source_content import decode_source


MAX_RESULTS = 100
MAX_LINES = 200
MAX_CHARS = 16_000
MAX_QUERY_CHARS = 1_000
MAX_PATH_CHARS = 4_096
EXCERPT_CHARS = 240
VERSIONS = {"current": "current_files", "baseline": "baseline_changed_files"}
# 对照里，每处改动的上下各留几行没改动的，好看出改的是哪里；更远的折叠起来。
UNCHANGED_ROWS = 3
# 长文件要分很多次读，每次都重新核对、重新数行太慢，所以把核对过的正文和每行的起点（紧凑地存，每行 8 个字节）留在内存里，合计最多 256 MB。
# 只限制留在内存里的总量，不限制文件大小：一个文件比这还大，也照样能读，只是这时内存里只留它一个。
MAX_CACHED_TEXT_BYTES = 256 * 1024 * 1024
SNAPSHOT_CONTEXT_KIND = "git-snapshot-v1"
_SNAPSHOT_MANIFEST_LOCK = RLock()
_LINE_END = re.compile(r"\r\n|[\n\r\v\f\x1c-\x1e\x85\u2028\u2029]")
_LINE_END_CHARS = "\n\r\v\f\x1c\x1d\x1e\x85\u2028\u2029"


def _relative_path(path, *, prefix=False):
    """_relative_path() 拒绝换了写法的路径（绝对路径、反斜杠、带 .. 或多余斜杠的），查询时只能用清单里原样记下的相对路径，例如 src/app.py，免得换个写法就指到别的文件。

    prefix 为真时，检查的是路径的开头部分，可以是空的，末尾也可以带一个斜杠。
    """
    if not isinstance(path, str) or len(path) > MAX_PATH_CHARS or "\0" in path or "\\" in path or PureWindowsPath(path).drive:
        raise ValueError("Context paths must be relative POSIX paths")
    if prefix and path == "":
        return path
    candidate = path[:-1] if prefix and path.endswith("/") else path
    if not candidate or any(part in {"", ".", ".."} for part in candidate.split("/")):
        raise ValueError("Context paths must be canonical relative paths")
    return path


def _integer(value, name, minimum, maximum=None):
    """_integer() 检查行号、数量这类数字，超出范围就明确报错；不悄悄改成允许的值，否则 AI 会以为拿到的就是它要的那一段，接着读时就会接错地方。"""
    if type(value) is not int or value < minimum or maximum is not None and value > maximum:
        raise ValueError("Invalid context " + name)
    return value


def prepare_snapshot_context(context):
    """prepare_snapshot_context() 给保存下来的那份代码写一份文件清单（context.json），返回代码所在的目录；清单里只有路径、大小、Git 编号这些信息，这里不读也不复制代码。AI 之后能查到哪些文件，都以清单为准。

    现在这一版和改动前那一版（current/baseline）的原文件，由 review_snapshot.py 一字节不差地一次写好；和 Git 给内容的编号（blob）对不对得上，等第一次真正读到那个文件时才核对。
    同一次审核的几个阶段共用这份清单；清单已经有了、内容却不一样，就报错，不把新的范围混进旧任务。
    选哪些路径，只决定 AI 用工具能看到什么；在没选中的关联文件里发现的问题，会不会让这次审核不通过，仍由 review_tasks.py 按必审的范围决定。
    要花多少时间，只看路径和这些信息一共有多长，和代码有多长无关。
    默认能看保存下来的全部文件，不只是选中要审的；follow_context 为 false 时，只有选中的文件写进清单。这时指定了行号的，现在这一版只能看那几行，改动前那一版不受限制。
    """
    allowed = {"snapshot_root", "current_files", "baseline_changed_files", "target_paths",
               "follow_context", "line_ranges"}
    if not isinstance(context, dict) or set(context) - allowed:
        raise ValueError("Invalid frozen snapshot context")
    root = Path(context["snapshot_root"]).absolute()
    if root.is_symlink() or not root.is_dir():
        raise ValueError("Snapshot context root must be an ordinary directory")
    follow = context.get("follow_context", True)
    if type(follow) is not bool:
        raise ValueError("follow_context must be a boolean")
    targets = context.get("target_paths", [])
    if not isinstance(targets, (list, tuple, set)):
        raise ValueError("Snapshot target paths must be a collection")
    targets = {_relative_path(path) for path in targets}
    line_ranges = context.get("line_ranges", {})
    if not isinstance(line_ranges, dict):
        raise ValueError("Snapshot line ranges must be a path map")
    for path, ranges in line_ranges.items():
        _relative_path(path)
        if not isinstance(ranges, list) or not ranges:
            raise ValueError("Snapshot line ranges must be nonempty lists")
        for interval in ranges:
            if not isinstance(interval, (list, tuple)) or len(interval) != 2:
                raise ValueError("Invalid snapshot line interval")
            _integer(interval[0], "range start", 1)
            _integer(interval[1], "range end", interval[0])
    manifest = {"context_kind": SNAPSHOT_CONTEXT_KIND}
    for version, key in VERSIONS.items():
        provided = context.get(key, {})
        if not isinstance(provided, dict):
            raise ValueError("Invalid snapshot metadata map")
        files = {}
        for path, record in sorted(provided.items()):
            _relative_path(path)
            if not follow and path not in targets:
                continue
            if not isinstance(record, dict):
                raise ValueError("Invalid snapshot metadata record")
            oid = record.get("oid")
            if not isinstance(oid, str) or len(oid) not in (40, 64) or any(char not in "0123456789abcdef" for char in oid):
                raise ValueError("Invalid snapshot Git object identity")
            mode = record.get("mode")
            if mode not in ("100644", "100755", "120000", "160000"):
                raise ValueError("Invalid snapshot Git object mode")
            size = record.get("size", record.get("bytes", 0))
            readable = record.get("readable", mode in ("100644", "100755"))
            if type(readable) is not bool:
                raise ValueError("Invalid snapshot readability")
            if size is not None or readable:
                _integer(size, "snapshot bytes", 0)
            files[path] = {"view_path": version + "/" + path, "oid": oid, "mode": mode,
                           "kind": record.get("kind", "blob"), "bytes": size, "lines": None,
                           "readable": readable and mode in ("100644", "100755")}
            if isinstance(record.get("reason"), str):
                files[path]["reason"] = record["reason"]
            if "change" in record:
                if record["change"] not in {"added", "modified", "unchanged", "deleted"}:
                    raise ValueError("Invalid snapshot change kind")
                files[path]["change"] = record["change"]
            if not follow and version == "current" and path in line_ranges:
                files[path]["line_ranges"] = sorted([list(interval) for interval in line_ranges[path]])
            if record.get("encoding") is not None:
                encoding = record["encoding"]
                if encoding not in {"utf-8", "utf-8-sig", "utf-16", "utf-16-le", "utf-16-be",
                                    "utf-32", "utf-32-le", "utf-32-be"}:
                    raise ValueError("Unsupported frozen text encoding")
                files[path]["encoding"] = encoding
        manifest[key] = files
    filename = root / "context.json"
    raw = (json.dumps(manifest, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode("utf-8")
    with _SNAPSHOT_MANIFEST_LOCK:
        if os.path.lexists(filename):
            with ContextStore(root)._projection_file("context.json") as (source, _):
                existing = source.read()
            if existing != raw:
                raise ValueError("Frozen context manifest belongs to a different snapshot scope")
        else:
            # 先写到临时文件，写完整了再换成正式名字：几个审核员会同时开始，不能让谁读到只写了一半的清单。上面的锁只管同一个程序里的，两个程序同时审同一个任务由 review_tasks.py 的任务锁挡住。
            temporary = None
            try:
                with tempfile.NamedTemporaryFile(dir=root, prefix=".context-", delete=False) as output:
                    temporary = Path(output.name)
                    output.write(raw)
                    os.fchmod(output.fileno(), 0o444)
                os.replace(temporary, filename)
            finally:
                if temporary is not None:
                    temporary.unlink(missing_ok=True)
    return root


class _UnavailableSource(ValueError):
    """_UnavailableSource 只标出这一个文件没法当文字读，例如二进制文件或链接，跳过它自己；保存的代码被人改过这类真正的故障不用它，照样报错，不会被盖住。"""


def _line_starts(text):
    """_line_starts() 按 str.splitlines() 分行的办法，记下每一行从第几个字符开始，最后记下全文的末尾；不复制每一行的内容，之后读任何一行都不用再从头数。

    按原文顺序认出 splitlines() 认的每一种换行符，Windows 的回车加换行（CRLF）只算一次；最后一行没有换行符，就另记一个全文末尾（EOF）的位置。
    只扫一遍全文，所花时间和全文长度成正比；每一行只多占 8 个字节记位置，占的内存随行数增长，几百万行也不用各建一个字符串和整数对象。
    """
    starts = array("Q", [0])
    starts.extend(match.end() for match in _LINE_END.finditer(text))
    if starts[-1] < len(text):
        starts.append(len(text))
    return starts


def _read_reply(path, version, record, start_line, line_count, start_column, char_limit, starts):
    """_read_reply() 从指定的行和列开始切出一段原文，长度有上限；正文和标了行号的正文，按同一个位置一起往后走，并写明下一次从哪里接着读。

    starts 是这份正文每一行开始的位置（_line_starts() 的结果），由调用方存着传进来，所以只切这一段，不必每次重新扫描全文。
    行数或字数，哪个先到上限就停在哪里，停在一行中间也可以。
    """
    _integer(start_line, "start_line", 1)
    _integer(line_count, "line_count", 1, MAX_LINES)
    _integer(start_column, "start_column", 1)
    _integer(char_limit, "char_limit", 1, MAX_CHARS)
    text = record["text"]
    total_lines = len(starts) - 1
    if start_line > total_lines + 1 or start_line == total_lines + 1 and start_column != 1:
        raise ValueError("Context cursor is past the file")
    if start_line <= total_lines and start_column > starts[start_line] - starts[start_line - 1] + 1:
        raise ValueError("Context column is past the line")
    pieces, numbered_pieces, remaining = [], [], char_limit
    cursor_line, cursor_column = start_line, start_column
    end_line, end_column = start_line, start_column - 1
    stop_line = min(total_lines + 1, start_line + line_count)
    while cursor_line < stop_line and remaining:
        line_start, line_end = starts[cursor_line - 1], starts[cursor_line]
        piece_start = line_start + cursor_column - 1
        piece = text[piece_start:min(line_end, piece_start + remaining)]
        pieces.append(piece)
        remaining -= len(piece)
        if piece:
            numbered_pieces.append(f"{cursor_line}: {piece}")
            end_line, end_column = cursor_line, cursor_column + len(piece) - 1
        cursor_column += len(piece)
        if cursor_column > line_end - line_start:
            cursor_line, cursor_column = cursor_line + 1, 1
    continuation = {"start_line": cursor_line, "start_column": cursor_column} if cursor_line <= total_lines else None
    return {"version": version, "path": path, "oid": record["oid"], "mode": record["mode"],
            "text": "".join(pieces), "numbered_text": "".join(numbered_pieces),
            "start_line": start_line, "start_column": start_column,
            "end_line": end_line, "end_column": end_column, "next": continuation,
            "total_lines": total_lines, "truncated": continuation is not None}


def _line_endings(text):
    """_line_endings() 找出全文用了哪几种换行符，最后一行没有换行符也算一种；对照只比每行的文字，换行符变没变要靠它才知道。"""
    endings = set(_LINE_END.findall(text))
    if text and text[-1] not in _LINE_END_CHARS:
        endings.add("")
    return endings


def _compare_rows(old, new, ranges=None):
    """_compare_rows() 把改动前和改动后的两组行排成一份对照，返回要显示的行、删了几行、加了几行。

    每行依次是旧行号、新行号、符号和原文：- 是删掉的，只有旧行号；+ 是加上的，只有新行号；没改动的两个行号都有。
    离改动远的行折叠成一行 "... N unchanged lines"。这一行开头没有行号，所以代码里恰好有同样一行字，也分得清。
    ranges 是现在这一版允许看的行，范围外的新行不显示。删掉的行没有新行号，就看它原来的位置挨不挨着允许看的行。
    """
    width = len(str(max(len(old), len(new), 1)))
    rows, removed, added = [], 0, 0

    def visible(first, last):
        return ranges is None or any(begin <= last and first <= end for begin, end in ranges)

    def add_unchanged(old_index, new_index, count):
        rows.extend(f"{old_index + step + 1:>{width}} {new_index + step + 1:>{width}}   {new[new_index + step]}"
                    for step in range(count) if visible(new_index + step + 1, new_index + step + 1))

    changes = SequenceMatcher(None, old, new).get_opcodes()
    for position, (kind, old_start, old_end, new_start, new_end) in enumerate(changes):
        if kind == "equal":
            head = UNCHANGED_ROWS if position > 0 else 0
            tail = UNCHANGED_ROWS if position < len(changes) - 1 else 0
            folded = old_end - old_start - head - tail
            if folded <= 1:
                # 折叠的提示自己也占一行，只能省下一行时不折叠。
                add_unchanged(old_start, new_start, old_end - old_start)
                continue
            add_unchanged(old_start, new_start, head)
            rows.append(f"... {folded} unchanged lines")
            add_unchanged(old_end - tail, new_end - tail, tail)
            continue
        # 只删不加时，new_start 和 new_start + 1 是删掉的地方上下两行的新行号。
        if visible(new_start + 1, new_end) if new_end > new_start else visible(new_start, new_start + 1):
            rows.extend(f"{number + 1:>{width}} {'':>{width}} - {old[number]}" for number in range(old_start, old_end))
            removed += old_end - old_start
        shown = [number for number in range(new_start, new_end) if visible(number + 1, number + 1)]
        rows.extend(f"{'':>{width}} {number + 1:>{width}} + {new[number]}" for number in shown)
        added += len(shown)
    return rows, removed, added


class ContextStore:
    """ContextStore 只按固定的清单查保存下来的代码：列文件、读文件、搜索、对照改动前后；不去找用户电脑上的其他文件，也不能运行或修改。"""

    def __init__(self, root, log_path=None):
        """__init__() 检查清单，以及查询记录写到哪里（log_path，必须在代码目录之外），有问题就报错；AI 能看到的，从此固定为清单里写明的新旧两版文件。"""
        self.root = Path(root).absolute()
        if self.root.is_symlink() or not self.root.is_dir():
            raise ValueError("Context root must be an ordinary directory")
        self._cache = OrderedDict()
        self._cache_bytes = 0
        self._verified = {}
        self._cache_lock = RLock()
        self.log_path = None
        if log_path is not None:
            log = Path(log_path).absolute()
            if log.is_symlink() or log.resolve() == self.root.resolve() or self.root.resolve() in log.resolve().parents:
                raise ValueError("Context audit log must be outside the projection")
            self.log_path = log
        try:
            manifest = json.loads(self._read_bytes("context.json").decode("utf-8"))
        except (UnicodeError, json.JSONDecodeError) as error:
            raise ValueError("Invalid context manifest") from error
        if (not isinstance(manifest, dict) or manifest.get("context_kind") != SNAPSHOT_CONTEXT_KIND
                or set(manifest) != {*VERSIONS.values(), "context_kind"}):
            raise ValueError("Invalid context manifest maps")
        self.files = {}
        for version, key in VERSIONS.items():
            files = manifest[key]
            if not isinstance(files, dict):
                raise ValueError("Invalid context manifest file map")
            for path, record in files.items():
                _relative_path(path)
                if not isinstance(record, dict) or record.get("view_path") != version + "/" + path:
                    raise ValueError("Invalid context manifest view path")
                oid = record.get("oid")
                if record.get("mode") not in ("100644", "100755", "120000", "160000") or not isinstance(oid, str) or not oid:
                    raise ValueError("Invalid context manifest file identity")
                if record.get("bytes") is not None or record.get("readable"):
                    _integer(record.get("bytes"), "manifest bytes", 0)
                if len(oid) not in (40, 64) or any(char not in "0123456789abcdef" for char in oid):
                    raise ValueError("Invalid snapshot Git object identity")
                if type(record.get("readable")) is not bool or record.get("lines") is not None:
                    raise ValueError("Invalid snapshot text metadata")
                if "line_ranges" in record:
                    ranges = record["line_ranges"]
                    if version != "current" or not isinstance(ranges, list) or not ranges:
                        raise ValueError("Invalid snapshot line scope")
                    for interval in ranges:
                        if not isinstance(interval, list) or len(interval) != 2:
                            raise ValueError("Invalid snapshot line interval")
                        _integer(interval[0], "range start", 1)
                        _integer(interval[1], "range end", interval[0])
            self.files[version] = files

    @contextmanager
    def _projection_file(self, relative):
        """_projection_file() 从代码目录开始一级一级往下打开保存下来的文件，每一级都不跟随链接；链接和管道这类特殊文件都拒绝，否则 AI 会读到用户电脑上的其他文件。

        每一级都从已经打开的上一级目录往下找，所以检查完以后再把某一级换成链接，也骗不过去。
        文件只能有一个硬链接（只有一个名字），免得清单上的路径其实是用户电脑上的另一个文件；遇到管道（FIFO）也不会停在那里等。
        第一次核对内容、以后检查有没有变，用的都是这里打开的同一个文件，不按路径再打开一次，免得读到中间被换掉的。
        """
        descriptor = None
        try:
            flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY
            descriptor = os.open(self.root, flags)
            parts = relative.split("/")
            for part in parts[:-1]:
                child = os.open(part, flags, dir_fd=descriptor)
                os.close(descriptor)
                descriptor = child
            child = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=descriptor)
            with os.fdopen(child, "rb") as source:
                metadata = os.fstat(source.fileno())
                if not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1:
                    raise ValueError("Context file must be an unlinked ordinary projection")
                yield source, metadata
        except OSError as error:
            raise ValueError("Context file is missing or unsafe") from error
        finally:
            if descriptor is not None:
                os.close(descriptor)

    @staticmethod
    def _signature(metadata):
        """_signature() 记下核对过的是哪个文件，以及看它有没有变要用到的几样信息；不能只比大小和修改时间，这两样改完还能改回去。"""
        return (metadata.st_dev, metadata.st_ino, metadata.st_size, metadata.st_mtime_ns,
                metadata.st_ctime_ns, metadata.st_mode, metadata.st_nlink)

    def _read_bytes(self, relative, limit=None, *, source=None):
        """_read_bytes() 从已经安全打开的同一个文件里读出内容，给了 limit 就有长度上限；读之前和读之后样子不一样，说明读的时候有人在改，就报错。

        limit 是清单上记的大小，最多只多读一个字节，够发现文件变长了就行。
        """
        if source is None:
            with self._projection_file(relative) as (opened, _):
                return self._read_bytes(relative, limit, source=opened)
        before = self._signature(os.fstat(source.fileno()))
        raw = source.read() if limit is None else source.read(limit + 1)
        if self._signature(os.fstat(source.fileno())) != before:
            raise ValueError("Frozen context file changed during read")
        return raw

    def _version(self, version):
        """_version() 只接受写明的版本名，写成别的就报错，不当成 current；current 是这次审核的代码，baseline 是改动过或删掉的文件原来的样子。"""
        if not isinstance(version, str) or version not in self.files:
            raise ValueError("Unknown context version")
        return self.files[version]

    def _text(self, path, version):
        """_text() 用到哪个文件才核对哪个，核对过就把正文和每行开始的位置留在内存里，以后每次查询，仍检查它和当时是不是同一个文件；读文件、搜索和对照改动前后，都从这里取。

        先用内容重新算一遍 Git 编号，和清单上的一致，再严格按文字编码解开。
        二进制文件、链接、子模块读不成文字，只是它们自己读不了，不影响查别的文件。
        每次都安全地打开文件，比较 inode、ctime、mtime、大小、模式和硬链接数，变了就报错；内存里那份清掉以后，也还记得第一次的样子，所以换成一个内容相同的新文件也不行。
        内存里放不下时，先清掉最久没用的（LRU），占了多少按正文和每行位置实际的大小算；特别大的文件可以自己占满，不会因为大就不让读。
        锁保护的是第一次装进内存和记账；拿到的正文和每行位置只读不改，几页可以同时用。几个查询同时来（FastMCP），也不会把同一个文件装两遍，或者算错占了多少内存。
        """
        _relative_path(path)
        files = self._version(version)
        if path not in files:
            raise ValueError("Unknown context path")
        record = files[path]
        if not record["readable"]:
            raise _UnavailableSource(record.get("reason", "not_text_source"))
        key = (version, path)
        with self._cache_lock, self._projection_file(record["view_path"]) as (source, metadata):
            signature = self._signature(metadata)
            if key in self._verified and self._verified[key] != signature:
                raise ValueError("Frozen context file changed")
            cached = self._cache.get(key)
            if cached is not None:
                self._cache.move_to_end(key)
                return cached[0], record, cached[1]
            raw = self._read_bytes(record["view_path"], record["bytes"], source=source)
            digest = hashlib.sha1() if len(record["oid"]) == 40 else hashlib.sha256()
            digest.update(f"blob {len(raw)}\0".encode("ascii"))
            digest.update(raw)
            if len(raw) != record["bytes"] or digest.hexdigest() != record["oid"]:
                raise ValueError("Frozen context file changed")
            text, reason = decode_source(raw)
            if text is None:
                raise _UnavailableSource(reason)
            starts = _line_starts(text)
            if self._signature(os.fstat(source.fileno())) != signature:
                raise ValueError("Frozen context file changed during validation")
            self._verified[key] = signature
            size = sys.getsizeof(text) + sys.getsizeof(starts)
            while self._cache and self._cache_bytes + size > MAX_CACHED_TEXT_BYTES:
                _, discarded = self._cache.popitem(last=False)
                self._cache_bytes -= discarded[2]
            self._cache[key] = (text, starts, size)
            self._cache_bytes += size
            return text, record, starts

    def _audit(self, tool, **values):
        """_audit() 记下 AI 查过什么，供事后核对，只写到调用方指定的、代码目录之外的文件里，没指定就不记；只记查的范围（哪一版、哪个文件或哪个开头的路径、从哪里开始、返回多少这些），不记搜的是什么字，也不记代码正文。"""
        if self.log_path is not None:
            flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK
            descriptor = os.open(self.log_path, flags, 0o600)
            with os.fdopen(descriptor, "a", encoding="utf-8") as output:
                metadata = os.fstat(output.fileno())
                if not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1:
                    raise ValueError("Context audit log must be an ordinary file")
                output.write(json.dumps({"tool": tool, **values}, ensure_ascii=False) + "\n")

    def list_files(self, version="current", prefix="", offset=0, limit=100):
        """list_files() 按原来的路径排序，一页一页列出清单上的文件，读不成文字的也列；next_offset 是下一页从第几个开始；不去翻保存代码的目录，也不列出清单上没有的文件。"""
        files = self._version(version)
        _relative_path(prefix, prefix=True)
        _integer(offset, "offset", 0)
        _integer(limit, "limit", 1, MAX_RESULTS)
        paths = sorted(path for path in files if path.startswith(prefix))
        page = [{"path": path, **{key: files[path][key] for key in ("view_path", "oid", "mode", "lines", "bytes")}}
                for path in paths[offset:offset + limit]]
        for item in page:
            record = files[item["path"]]
            item.update({key: record[key] for key in ("kind", "readable")})
            if "line_ranges" in record:
                item["line_ranges"] = record["line_ranges"]
            if "change" in record:
                item["change"] = record["change"]
        next_offset = offset + len(page) if offset + len(page) < len(paths) else None
        self._audit("list_files", version=version, prefix=prefix, offset=offset, returned=len(page), total=len(paths))
        return {"version": version, "prefix": prefix, "files": page, "offset": offset,
                "next_offset": next_offset, "total": len(paths)}

    def read_file(self, path, version="current", start_line=1, line_count=200, start_column=1, char_limit=16000):
        """read_file() 返回一个文件里的一段原文，长度有上限，换行保持原样；并在 next 里写明下一次从哪个字符接着读，所以很长的一行也能分几次读完。

        行和列都从 1 数起，列按 Unicode 字符数；行数或字数，哪个先到上限就停在哪里，next 指向还没给出的正文，不会丢掉长行的后半截。
        numbered_text 给同一段原文标上原来的行号，方便引用时对位置；行号只是给人看的，当证据的原文仍是 text，从一行中间接着读时，从第几列开始仍看 start_column。
        第一次读时核对原文，记下每行开始的位置；只要还留在内存里，以后安全地查过还是同一个文件，就只取这一段，不重复扫描全文。
        只允许看某几行的文件，从别的行开始读会报错，读到这一段的末尾就停；后面还有允许看的行，next 就直接指到那里。
        读不成文字的文件不报错，返回 readable 为 false 和原因。
        """
        _integer(start_line, "start_line", 1)
        _integer(line_count, "line_count", 1, MAX_LINES)
        _integer(start_column, "start_column", 1)
        _integer(char_limit, "char_limit", 1, MAX_CHARS)
        try:
            text, record, starts = self._text(path, version)
        except _UnavailableSource as error:
            record = self._version(version)[path]
            return {"version": version, "path": path, "oid": record["oid"], "mode": record["mode"],
                    "readable": False, "reason": str(error), "text": None, "next": None}
        ranges = record.get("line_ranges")
        if ranges is not None:
            interval = next((interval for interval in ranges if interval[0] <= start_line <= interval[1]), None)
            if interval is None:
                raise ValueError("Read starts outside selected line ranges")
            line_count = min(line_count, interval[1] - start_line + 1)
        result = _read_reply(path, version, {**record, "text": text}, start_line, line_count, start_column, char_limit, starts)
        if ranges is not None:
            cursor = result["next"]
            if cursor is not None and not any(begin <= cursor["start_line"] <= end for begin, end in ranges):
                following = next((begin for begin, _ in ranges if begin > cursor["start_line"]), None)
                result["next"] = {"start_line": following, "start_column": 1} if following is not None else None
            result["truncated"] = result["next"] is not None
            result["scope_limited"] = True
        self._audit("read_file", version=version, path=path, start_line=start_line, start_column=start_column,
                    returned_chars=len(result["text"]), truncated=result["truncated"])
        return result

    def compare_file(self, path, old_path="", start_row=1, start_column=1, char_limit=MAX_CHARS):
        """compare_file() 把一个文件改动前和改动后的两版排在一起，- 是删掉的行，+ 是加上的行；AI 靠它看出改动时少了什么，只读现在这一版是看不出来的。

        每行怎么排、哪些行会折叠，见 _compare_rows()。行号和符号不是代码的一部分，引用时只取后面的原文。
        没显示完时，next 写明下一次从对照的第几行、第几个字符接着看；行数或字数，哪个先到上限就停在哪里。
        换过位置的文件，要用 old_path 写明原来的路径，否则新旧两个路径各自只有一版，没法对照。
        只有一版、没改动，或者有一版读不成文字时，不报错，comparison 是空的，reason 写明原因。
        只允许看某几行的文件，范围外的改动不显示，这时 scope_limited 为 true，免得 AI 以为别处没改。
        只比每行的文字；换行符变了，看 line_endings_changed。
        """
        old_path = old_path or path
        _relative_path(path)
        _relative_path(old_path)
        current, baseline = self.files["current"].get(path), self.files["baseline"].get(old_path)
        if baseline is None and (current is None or old_path != path):
            raise ValueError("Unknown context path")
        reply = {"path": path, "old_path": old_path, "comparison": None, "next": None}
        if current is None:
            return {**reply, "reason": "deleted"}
        if baseline is None:
            return {**reply, "reason": "unchanged" if current.get("change") == "unchanged" else "no_old_version"}
        try:
            old, new = self._text(old_path, "baseline")[0], self._text(path, "current")[0]
        except _UnavailableSource as error:
            return {**reply, "reason": str(error)}
        ranges = current.get("line_ranges")
        rows, removed, added = _compare_rows(old.splitlines(), new.splitlines(), ranges)
        text = "".join(row + "\n" for row in rows)
        page = _read_reply(path, "current", {**current, "text": text}, start_row, MAX_LINES, start_column, char_limit,
                           _line_starts(text))
        cursor = page["next"]
        reply.update(comparison=page["text"], removed_lines=removed, added_lines=added, total_rows=len(rows),
                     next=cursor and {"start_row": cursor["start_line"], "start_column": cursor["start_column"]},
                     line_endings_changed=_line_endings(old) != _line_endings(new), scope_limited=ranges is not None)
        self._audit("compare_file", path=path, old_path=old_path, start_row=start_row, start_column=start_column,
                    returned_chars=len(page["text"]), truncated=cursor is not None)
        return reply

    def search(self, query, version="current", prefix="", offset=0, limit=100):
        """search() 按路径和行号的顺序一页一页给出搜到的行，原样匹配，区分大小写；一行里出现几次，也只报第一次的位置。

        只给第一次出现的地方附近的一小段，免得特别长的一行绕过长度上限；要当完整的证据，得再用 read_file() 接着读。
        为了报出准确的总数（total），会把能看的行全部找一遍，但搜到的行只留当前这一页，所以命中再多，它们占的内存也由 limit 限住。
        找得快不快，看 Python 自己查找字符串的办法；不接受正则表达式，也不接受能执行的查询。
        读不成文字的文件会跳过，并列在 unreadable 里，免得让人以为找过了；最多列 100 个，一共多少看 unreadable_total。
        """
        files = self._version(version)
        _relative_path(prefix, prefix=True)
        _integer(offset, "offset", 0)
        _integer(limit, "limit", 1, MAX_RESULTS)
        if not isinstance(query, str) or not query or len(query) > MAX_QUERY_CHARS or query.splitlines() != [query]:
            raise ValueError("Context search requires one nonempty bounded literal line")
        matches, total, unreadable = [], 0, []
        for path in sorted(path for path in files if path.startswith(prefix)):
            try:
                text, record, starts = self._text(path, version)
            except _UnavailableSource as error:
                unreadable.append({"path": path, "reason": str(error)})
                continue
            for number in range(1, len(starts)):
                if "line_ranges" in record and not any(begin <= number <= end for begin, end in record["line_ranges"]):
                    continue
                start, end = starts[number - 1], starts[number]
                if text[max(start, end - 2):end] == "\r\n":
                    end -= 2
                elif end > start and text[end - 1] in _LINE_END_CHARS:
                    end -= 1
                position = text.find(query, start, end)
                if position < 0:
                    continue
                column = position - start
                if offset <= total < offset + limit:
                    # 第一次出现的地方，前面最多留 60 个字符；这样即使它在一行里很靠后，也不会因为只截行首，就看不到找到了什么。
                    excerpt_start = max(0, column - 60)
                    excerpt = text[start + excerpt_start:min(end, start + excerpt_start + EXCERPT_CHARS)]
                    matches.append({"path": path, "line": number, "column": column + 1,
                                    "text": excerpt, "match_length": len(query), "excerpt_start_column": excerpt_start + 1,
                                    "excerpt_truncated": excerpt_start > 0 or excerpt_start + len(excerpt) < end - start})
                total += 1
        next_offset = offset + len(matches) if offset + len(matches) < total else None
        self._audit("search", version=version, prefix=prefix, query_chars=len(query), offset=offset,
                    returned=len(matches), total=total)
        result = {"version": version, "query": query, "prefix": prefix, "matches": matches,
                  "offset": offset, "next_offset": next_offset, "total": total,
                  "unreadable": unreadable[:MAX_RESULTS], "unreadable_total": len(unreadable)}
        return result
