"""按页生成有尺寸上限的 PDF 原页预览。"""

from pathlib import Path

from app.documents.extraction.common import DocumentReadError


def render_pdf_preview(path: Path, page_number: int) -> bytes:
    import fitz

    try:
        with fitz.open(path) as document:
            if page_number < 1 or page_number > document.page_count:
                raise DocumentReadError("PDF 页码不存在。")
            page = document[page_number - 1]
            longest = max(page.rect.width, page.rect.height)
            if longest <= 0:
                raise DocumentReadError("PDF 页面尺寸无效。")
            scale = min(2.0, 1800 / longest)
            return page.get_pixmap(
                matrix=fitz.Matrix(scale, scale), colorspace=fitz.csRGB, alpha=False
            ).tobytes("png")
    except DocumentReadError:
        raise
    except Exception as exc:
        raise DocumentReadError("PDF 页面暂时无法预览，请下载原文件核实。") from exc
