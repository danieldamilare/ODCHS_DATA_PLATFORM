"""
Define a single interface for extracting images for OCR pipelines
"""

from collections.abc import Callable
import os
from pathlib import Path
import shutil
import zipfile
from app.enrollment.utils import is_image_extension
from werkzeug.utils import secure_filename
import pypdfium2 as pdfium


class UnsupportedFormatError(Exception):
    pass


ExtractorFn = Callable[[str, str], list[str]]


class Extractors:

    def __init__(self) -> None:
        self.extract_functions: dict[str, ExtractorFn] = {}

    def extract(self, file_path: str, to_folder: str) -> list[str]:
        src = Path(file_path)
        dest = Path(to_folder)

        if not src.is_file():
            raise FileNotFoundError(f"Source file not found: '{file_path}'")

        if not dest.is_dir():
            raise NotADirectoryError(
                f"Destination folder does not exist: '{to_folder}'"
            )

        ext = src.suffix.lower()
        if ext not in self.extract_functions:
            raise UnsupportedFormatError(f"Unsupported file format: '{ext}'")

        return self.extract_functions[ext](file_path, to_folder)

    @property
    def supported_extensions(self) -> tuple[str, ...]:
        return tuple(self.extract_functions.keys())

    def register(
        self, file_type: list[str] | str
    ) -> Callable[[ExtractorFn], ExtractorFn]:
        def decorator(func: ExtractorFn) -> ExtractorFn:
            types = [file_type] if isinstance(file_type, str) else file_type
            for f in types:
                self.extract_functions[f.lower()] = func
            return func

        return decorator

    def is_supported(self, filename: str):
        ext = Path(filename).suffix.lower()
        return ext in self.extract_functions


extractors = Extractors()


@extractors.register(".zip")
def extract_zip(file_path: str, to_folder: str) -> list[str]:
    extracted_paths: list[str] = []
    with zipfile.ZipFile(file_path) as zf:
        for idx, file in enumerate(zf.infolist()):
            if file.is_dir() or not is_image_extension(file.filename):
                continue
            current_name = file.filename
            file.filename = secure_filename(f"{idx}_{current_name}")
            zf.extract(current_name, to_folder)
            extracted_paths.append(os.path.join(to_folder, file.filename))
    return sorted(extracted_paths)


@extractors.register(".pdf")
def extract_pdf(
    file_path: str,
    to_folder: str,
    fmt: str = "JPEG",
    dpi: int = 150,
) -> list[str]:
    ext = "jpg" if fmt.upper() == "JPEG" else "png"
    pil_fmt = "JPEG" if ext == "jpg" else "PNG"
    save_kwargs = {"quality": 80, "optimize": True} if pil_fmt == "JPEG" else {}
    scale = dpi / 72.0

    extracted_paths: list[str] = []
    pdf = pdfium.PdfDocument(file_path)

    try:
        for page_num, page in enumerate(pdf, start=1):
            bitmap = page.render(scale=scale)
            pil_image = bitmap.to_pil()

            out_path = os.path.join(to_folder, f"page_{page_num:04d}.{ext}")
            pil_image.save(out_path, pil_fmt, **save_kwargs)
            extracted_paths.append(out_path)

            bitmap.close()
            page.close()
    finally:
        pdf.close()
    return extracted_paths


@extractors.register([".jpeg", ".jpg", ".png", ".webp"])
def extract_image(file_path: str, to_folder: str) -> list[str]:
    safe_name = secure_filename(os.path.basename(file_path))
    dest_path = os.path.join(to_folder, safe_name)
    shutil.copy2(file_path, dest_path)
    return [dest_path]
