"""本地离线 OCR 适配器：优先调用 Windows 原生 WinRT OCR（零第三方依赖），其次回退 tesseract。"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any

_OCR_CACHE: dict[str, Any] | None = None

_WINRT_PS1 = r'''
param([string]$ImgPath)
Add-Type -AssemblyName System.Runtime.WindowsRuntime
$asTaskGeneric = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
    $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1'
})[0]
function Await($WinRtTask, $ResultType) {
    $asTask = $asTaskGeneric.MakeGenericMethod($ResultType)
    $netTask = $asTask.Invoke($null, @($WinRtTask))
    $netTask.Wait(-1) | Out-Null
    $netTask.Result
}
[void][Windows.Storage.StorageFile, Windows.Storage, ContentType=WindowsRuntime]
[void][Windows.Graphics.Imaging.BitmapDecoder, Windows.Graphics.Imaging, ContentType=WindowsRuntime]
[void][Windows.Media.Ocr.OcrEngine, Windows.Foundation, ContentType=WindowsRuntime]
[void][Windows.Globalization.Language, Windows.Globalization, ContentType=WindowsRuntime]
$file = Await ([Windows.Storage.StorageFile]::GetFileFromPathAsync($ImgPath)) ([Windows.Storage.StorageFile])
$stream = Await ($file.OpenAsync([Windows.Storage.FileAccessMode]::Read)) ([Windows.Storage.Streams.IRandomAccessStream])
$decoder = Await ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($stream)) ([Windows.Graphics.Imaging.BitmapDecoder])
$softBmp = Await ($decoder.GetSoftwareBitmapAsync()) ([Windows.Graphics.Imaging.SoftwareBitmap])
$engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromUserProfileLanguages()
if (-not $engine) {
    $lang = [Windows.Globalization.Language]::new("zh-Hans-CN")
    $engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromLanguage($lang)
}
if (-not $engine) {
    throw "No WinRT OCR language pack installed"
}
$res = Await ($engine.RecognizeAsync($softBmp)) ([Windows.Media.Ocr.OcrResult])
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
Write-Output (($res.Lines | ForEach-Object { $_.Text }) -join "`n")
'''


def clean_ocr_cjk_spacing(text: str) -> str:
    """移除 WinRT OCR 在中文单字之间插入的多余空格，保留英文单词空格与段落换行。"""
    lines = []
    for ln in (text or "").replace("\r\n", "\n").split("\n"):
        s = re.sub(r"(?<=[\u4e00-\u9fff])[ \t]+(?=[\u4e00-\u9fff])", "", ln)
        s = re.sub(r"[ \t]{2,}", " ", s).strip()
        if s:
            lines.append(s)
    return "\n".join(lines)


def ocr_available() -> dict[str, Any]:
    global _OCR_CACHE
    if _OCR_CACHE is not None:
        return dict(_OCR_CACHE)
    winrt = False
    if os.name == "nt" and shutil.which("powershell"):
        try:
            p = subprocess.run(
                ["powershell", "-NoProfile", "-Command",
                 "[void][Windows.Media.Ocr.OcrEngine, Windows.Foundation, ContentType=WindowsRuntime]; "
                 "([Windows.Media.Ocr.OcrEngine]::AvailableRecognizerLanguages | ForEach-Object { $_.LanguageTag }) -join ','"],
                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=8,
            )
            winrt = p.returncode == 0 and bool(p.stdout.strip())
        except Exception:
            winrt = False
    tess = shutil.which("tesseract") is not None
    _OCR_CACHE = {"available": winrt or tess, "winrt": winrt, "tesseract": tess,
                  "engine": "winrt" if winrt else ("tesseract" if tess else None)}
    return dict(_OCR_CACHE)


def _run_winrt(img_path: Path, tmp_dir: Path) -> str:
    ps_path = tmp_dir / "ocr.ps1"
    ps_path.write_text(_WINRT_PS1, encoding="utf-8-sig")
    proc = subprocess.run(
        ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(ps_path), str(img_path)],
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=20,
    )
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.strip() or "WinRT OCR 执行失败")
    return proc.stdout.strip()


def _run_tesseract(img_path: Path) -> str:
    proc = subprocess.run(
        ["tesseract", str(img_path), "stdout", "-l", "chi_sim+eng"],
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=20,
    )
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.strip() or "tesseract 执行失败")
    return proc.stdout.strip()


def ocr_image_bytes(image_bytes: bytes, suffix: str = ".png") -> dict[str, Any]:
    if not image_bytes:
        raise ValueError("图片内容为空")
    ext = suffix if suffix.startswith(".") else f".{suffix}"
    if ext.lower() not in (".png", ".jpg", ".jpeg", ".bmp", ".webp"):
        ext = ".png"
    with tempfile.TemporaryDirectory() as td:
        tmp_dir = Path(td)
        img_path = tmp_dir / f"upload{ext}"
        img_path.write_bytes(image_bytes)
        errors: list[str] = []
        if os.name == "nt" and shutil.which("powershell"):
            try:
                raw = _run_winrt(img_path, tmp_dir)
                return {"ok": True, "text": clean_ocr_cjk_spacing(raw), "engine": "winrt"}
            except Exception as exc:
                errors.append(f"winrt: {exc}")
        if shutil.which("tesseract"):
            try:
                raw = _run_tesseract(img_path)
                return {"ok": True, "text": clean_ocr_cjk_spacing(raw), "engine": "tesseract"}
            except Exception as exc:
                errors.append(f"tesseract: {exc}")
        raise RuntimeError("本机无可用 OCR 引擎（" + ("; ".join(errors) or "未检测到 WinRT OCR 或 tesseract") + "）")
