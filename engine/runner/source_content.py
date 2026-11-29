"""source_content.py 只按明确编码读取源码正文，不把无法理解的字节冒充文本。"""

from __future__ import annotations

import codecs


UNREVIEWED_CONTENT = "binary_or_non_utf8"
_BOM_ENCODINGS = ((codecs.BOM_UTF32_BE, "utf-32"), (codecs.BOM_UTF32_LE, "utf-32"),
                  (codecs.BOM_UTF16_BE, "utf-16"), (codecs.BOM_UTF16_LE, "utf-16"))


def decode_source(raw, *, final=True):
    """decode_source() 严格读取 UTF-8 或带明确 BOM 的 UTF-16/32，返回正文及编码，失败返回未审核原因。

    不猜测系统编码或使用替换字符；UTF-8 BOM 保留原文，其他 BOM 只确定字节序，不进入解码后的源码正文。
    final=False 仅供有界读取的前缀检查，允许末尾尚未收到完整码元；它不证明完整文件可以解码。
    解码后的 NUL 仍视为不支持的正文，避免把二进制或无 BOM 的宽字符编码送成普通文本。
    字节检查和解码均随已读取字节数线性增长，调用方仍负责原始字节身份和读取失败。
    """
    # UTF-32 LE 的标记以 UTF-16 LE 标记开头，必须先匹配四字节标记，避免错误地拆成两字节码元。
    encoding = next((name for marker, name in _BOM_ENCODINGS if raw.startswith(marker)), "utf-8")
    try:
        text = codecs.getincrementaldecoder(encoding)(errors="strict").decode(raw, final=final)
    except UnicodeDecodeError:
        return None, UNREVIEWED_CONTENT
    if "\0" in text:
        return None, UNREVIEWED_CONTENT
    return text, encoding
