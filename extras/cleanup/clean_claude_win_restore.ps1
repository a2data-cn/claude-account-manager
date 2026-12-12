# Claude backup restore engine (embedded into the cleaner .bat, launched via base64+iex).
# All inputs via env vars; stats written to stats file; detailed log to CL_LOG (UTF-8).
# Credential protection: if a path matches the whitelist AND the target already exists,
# keep current (do NOT restore), so the machine's current login/sk is preserved.
$ErrorActionPreference = 'Stop'
function BJ { [TimeZoneInfo]::ConvertTimeBySystemTimeZoneId([DateTime]::UtcNow,'China Standard Time').ToString('yyyy-MM-dd HH:mm:ss') }

$src     = $env:CL_BK_DIR
$dry     = ($env:CL_DRYRUN -eq '1')
$log     = $env:CL_LOG
$stats   = $env:CL_STATS
$isAdmin = ($env:CL_IS_ADMIN -eq '1')
$doReg   = ($env:CL_RESTORE_REG -eq '1')
$remap   = $env:CL_TARGET_ROOT   # automated-test target remap only; always empty in production

$restored=0; $preserved=0; $failed=0; $regok=0; $regfail=0; $regskip=0

function Write-Log($s) { Add-Content -LiteralPath $log -Value ("[" + (BJ) + "] " + $s) -Encoding UTF8 }

# Credential whitelist: given a target path, return the protect-root if matched, else $null.
function Get-ProtectRoot($t) {
  $fileRe = @(
    '\\\.claude\\\.credentials\.json$',
    '\\\.claude\.json$',
    '\\\.claude\.json\.backup$',
    '\\\.claude\.json\.bak-[^\\]*$',
    '\\AppData\\Roaming\\Claude\\buddy-tokens\.json$',
    '\\AppData\\Roaming\\Claude\\ant-did$',
    '\\AppData\\Roaming\\Claude\\Local State$'
  )
  foreach($re in $fileRe){ if($t -imatch $re){ return $t } }
  foreach($d in @('Local Storage','Session Storage','Network','IndexedDB','WebStorage')){
    $re = '(?i)^(.*\\AppData\\Roaming\\Claude\\' + [regex]::Escape($d) + ')(\\.*)?$'
    $m = [regex]::Match($t, $re)
    if($m.Success){ return $m.Groups[1].Value }
  }
  return $null
}

function Target-From($rel) {
  $i = $rel.IndexOf('\')
  if($i -lt 0){ $drive=$rel; $rest='' } else { $drive=$rel.Substring(0,$i); $rest=$rel.Substring($i+1) }
  if([string]::IsNullOrEmpty($remap)){ return ($drive + ':\' + $rest) }
  else { return (Join-Path $remap (Join-Path $drive $rest)) }
}

Write-Log "==== RESTORE BEGIN src=$src dryrun=$dry admin=$isAdmin reg=$doReg remap=$remap ===="

$filesRoot = Join-Path $src 'files'
if(Test-Path -LiteralPath $filesRoot){
  $all = Get-ChildItem -LiteralPath $filesRoot -Recurse -File -Force -ErrorAction SilentlyContinue
  foreach($f in $all){
    $target = $null
    try {
      $rel = $f.FullName.Substring($filesRoot.Length).TrimStart('\')
      $target = Target-From $rel
      $proot = Get-ProtectRoot $target
      if($proot -ne $null -and (Test-Path -LiteralPath $proot)){
        $preserved++; Write-Log "PRESERVE(credential,keep-current) -- $target -- root=$proot"; continue
      }
      if($dry){ $restored++; Write-Log "WILL-RESTORE -- $target"; continue }
      $parent = [System.IO.Path]::GetDirectoryName($target)
      if(-not (Test-Path -LiteralPath $parent)){ New-Item -ItemType Directory -Force -Path $parent | Out-Null }
      Copy-Item -LiteralPath $f.FullName -Destination $target -Force
      $restored++; Write-Log "RESTORE-OK -- $target"
    } catch { $failed++; Write-Log "RESTORE-FAIL -- $target -- $($_.Exception.Message)" }
  }
} else { Write-Log "NO files dir in backup: $filesRoot" }

if($doReg){
  $regDir = Join-Path $src 'registry'
  if(Test-Path -LiteralPath $regDir){
    foreach($r in (Get-ChildItem -LiteralPath $regDir -Filter *.reg -File -ErrorAction SilentlyContinue)){
      try {
        $needAdmin = Select-String -LiteralPath $r.FullName -Pattern 'HKEY_LOCAL_MACHINE' -Quiet -ErrorAction SilentlyContinue
        if($needAdmin -and -not $isAdmin){ $regskip++; Write-Log "REG-SKIP(need-admin) -- $($r.Name)"; continue }
        if($dry){ $regok++; Write-Log "WILL-IMPORT-REG -- $($r.Name)"; continue }
        $oldEAP=$ErrorActionPreference; $ErrorActionPreference='Continue'
        & reg.exe import $r.FullName 2>&1 | Out-Null
        $code=$LASTEXITCODE
        $ErrorActionPreference=$oldEAP
        if($code -eq 0){ $regok++; Write-Log "REG-IMPORT-OK -- $($r.Name)" }
        else { $regfail++; Write-Log "REG-IMPORT-FAIL(exit=$code) -- $($r.Name)" }
      } catch { $regfail++; Write-Log "REG-IMPORT-FAIL -- $($r.Name) -- $($_.Exception.Message)" }
    }
  } else { Write-Log "NO registry dir in backup: $regDir" }
}

Write-Log "==== RESTORE END restored=$restored preserved=$preserved failed=$failed regok=$regok regfail=$regfail regskip=$regskip ===="
Set-Content -LiteralPath $stats -Value ("RESTORED=$restored`r`nPRESERVED=$preserved`r`nFAILED=$failed`r`nREGOK=$regok`r`nREGFAIL=$regfail`r`nREGSKIP=$regskip`r`n") -Encoding ASCII -NoNewline
