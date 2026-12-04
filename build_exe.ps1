$ErrorActionPreference = "Stop"

Write-Host "=== LiveLyric EXE 빌드 시작 ===" -ForegroundColor Cyan

# PyInstaller 설치 여부 확인
python -c "import PyInstaller" 2>$null
if ($LASTEXITCODE -ne 0) {
    Write-Host "PyInstaller가 없어 설치를 진행합니다..." -ForegroundColor Yellow
    python -m pip install pyinstaller
}

New-Item -ItemType Directory -Force -Path "build" | Out-Null

# 트레이와 동일한 음표 아이콘(build/live_lyric.ico) 생성
$iconScript = @"
import os
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PyQt6.QtCore import QRect, Qt
from PyQt6.QtGui import QColor, QFont, QPainter, QPen, QPixmap
from PyQt6.QtWidgets import QApplication

app = QApplication([])
pix = QPixmap(128, 128)
pix.fill(Qt.GlobalColor.transparent)
p = QPainter(pix)
p.setRenderHint(QPainter.RenderHint.Antialiasing)
p.setBrush(QColor(18, 24, 34, 245))
p.setPen(QPen(QColor(0, 200, 255, 255), 6))
p.drawRoundedRect(8, 8, 112, 112, 28, 28)
font = QFont("Malgun Gothic", 54)
font.setBold(True)
p.setFont(font)
p.setPen(QColor(0, 215, 255, 255))
p.drawText(QRect(0, 0, 128, 128), Qt.AlignmentFlag.AlignCenter, "♪")
p.end()
ok = pix.save("build/live_lyric.ico", "ICO")
print("icon generated:", ok)
"@

$iconScript | python -
python -m PyInstaller --noconfirm --clean LiveLyric.spec

if (Test-Path "dist/LiveLyric.exe") {
    $sizeMB = [Math]::Round((Get-Item "dist/LiveLyric.exe").Length / 1MB, 1)
    Write-Host "=== 빌드 성공: dist\LiveLyric.exe ($sizeMB MB) ===" -ForegroundColor Green
} else {
    throw "dist\LiveLyric.exe 생성에 실패했습니다."
}
