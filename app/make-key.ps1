# 오늘공판 출시용 서명 키 만들기. '서명키만들기.bat'을 더블클릭하면 실행된다.
# 비밀번호는 이 PC의 android\keystore.properties 에만 저장되고 GitHub에는 올라가지 않는다.
param(
    [string]$KeyFile = "C:\Users\user\android-tools\keys\oneulgongpan-upload.jks",
    [string]$PropsFile = (Join-Path $PSScriptRoot "android\keystore.properties"),
    [string]$TestPassword = ""   # 점검용. 평소에는 비워 둔다
)
$keytool = "C:\Users\user\android-tools\jdk\bin\keytool.exe"
function ConvertTo-Plain($s) { (New-Object System.Net.NetworkCredential("", $s)).Password }

Write-Host ""
Write-Host "  오늘공판 서명 키 만들기" -ForegroundColor Green
Write-Host ""
if (Test-Path $KeyFile) {
    Write-Host "  이미 만들어진 키가 있습니다. 아무것도 바꾸지 않았습니다." -ForegroundColor Yellow
    exit 2
}
if ($TestPassword) { $pw = $TestPassword } else {
    Write-Host "  비밀번호를 정해 주세요. 영문과 숫자로 8자 이상입니다."
    Write-Host "  종이에 먼저 적어 두세요. 글자를 쳐도 화면에는 * 로 보입니다."
    Write-Host ""
    while ($true) {
        $pw = ConvertTo-Plain (Read-Host "  비밀번호" -AsSecureString)
        if ($pw -notmatch '^[A-Za-z0-9]{8,}$') { Write-Host "  영문과 숫자만, 8자 이상으로 다시 넣어 주세요." -ForegroundColor Yellow; continue }
        if ($pw -cne (ConvertTo-Plain (Read-Host "  한 번 더" -AsSecureString))) { Write-Host "  두 번 넣은 것이 다릅니다. 처음부터 다시 넣어 주세요." -ForegroundColor Yellow; continue }
        break
    }
}
New-Item -ItemType Directory -Force (Split-Path $KeyFile) | Out-Null
$env:ONEUL_KEY_PW = $pw
& $keytool -genkeypair -keystore $KeyFile -alias upload -keyalg RSA -keysize 2048 -validity 10000 -dname "CN=Oneulgongpan, C=KR" -storepass:env ONEUL_KEY_PW -keypass:env ONEUL_KEY_PW
$code = $LASTEXITCODE
$env:ONEUL_KEY_PW = $null
if ($code -ne 0 -or -not (Test-Path $KeyFile)) {
    Write-Host "  키를 만들지 못했습니다. 이 화면을 캡처해서 보내 주세요." -ForegroundColor Red
    exit 1
}
$text = "storeFile=" + $KeyFile.Replace("\", "/") + "`nstorePassword=$pw`nkeyAlias=upload`nkeyPassword=$pw`n"
[IO.File]::WriteAllText($PropsFile, $text, (New-Object Text.UTF8Encoding($false)))
Write-Host ""
Write-Host "  다 됐습니다!" -ForegroundColor Green
Write-Host "  1. 비밀번호를 적은 종이를 잘 보관하세요."
Write-Host "  2. 지금 열리는 폴더의 키 파일을 USB에 복사해 두세요."
Write-Host "  3. 클로드에게 '키 만들었어' 라고 알려 주세요. 비밀번호는 알려 주지 마세요."
if (-not $TestPassword) { explorer.exe (Split-Path $KeyFile) }
exit 0
