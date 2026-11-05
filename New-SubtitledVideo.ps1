#Requires -Version 7.0
<#
.SYNOPSIS
    Local, private ASMR/audio -> subtitled MP4 pipeline.
    Transcribes (and optionally translates) audio with faster-whisper on your
    GPU, then burns bilingual subtitles onto an MP4 that plays anywhere.

.DESCRIPTION
    100% local. Nothing is uploaded. Uses the already-installed faster-whisper
    (CTranslate2 + CUDA) for ASR and ffmpeg for muxing/burning.

    For each input audio/video file it will:
      1. Produce sidecar subtitles:  <base>.ja.srt / .vtt  (Japanese transcript)
                                      <base>.en.srt / .vtt  (English translation)
      2. Build  <base>.subbed.mp4  = cover art (or waveform/black) + audio +
         hard-burned subtitles (JA on top, EN below by default).

    Existing sidecars are reused unless -Force. A pre-existing generic
    "<base>.srt" (e.g. an older transcript you made) is auto-adopted as the
    Japanese track if "<base>.ja.srt" doesn't exist.

.PARAMETER Path
    A file OR a folder. Folders process every audio/video file inside
    (add -Recurse to descend into subfolders).

.EXAMPLE
    # One folder, Japanese + English burned, cover art auto-found:
    .\New-SubtitledVideo.ps1 -Path "D:\...\Creator23 クリエイター23"

.EXAMPLE
    # Whole library, recurse, English-only subs, waveform background:
    .\New-SubtitledVideo.ps1 -Path "D:\Resources\Media\Music\Asmr" -Recurse -Subs en -Background waveform

.EXAMPLE
    # Just make the .srt/.vtt files, no video:
    .\New-SubtitledVideo.ps1 -Path ".\track.mp3" -SubsOnly
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory, Position = 0)]
    [string]$Path,

    [string]$OutDir,                                  # default: next to source
    [switch]$Recurse,

    [ValidateSet('whisper', 'parakeet', 'animewhisper')]
    [string]$Engine = 'whisper',                      # animewhisper = litagin/anime-whisper CT2 (JA, ASMR-tuned)

    [string]$Model = 'large-v3',                      # whisper model (or a local CT2 dir)
    [string]$Language = 'ja',                         # source lang; '' or 'auto' = detect
    [ValidateSet('both', 'ja', 'en')]
    [string]$Subs = 'both',

    [ValidateSet('cuda', 'cpu')]
    [string]$Device = 'cuda',
    [string]$Compute = 'float16',                     # float16/int8_float16/int8
    [switch]$NoVad,
    [switch]$WordTimestamps,                          # per-word timing + sentence-split cues (fixes <1s cue collapse)

    [ValidateSet('cover', 'waveform', 'black')]
    [string]$Background = 'cover',
    [string]$Cover,                                   # force a specific cover image
    [int]$Width = 1280,
    [int]$Height = 720,
    [string]$Font = 'Meiryo',
    [int]$FontSize = 24,

    [switch]$SubsOnly,                                # transcribe only, skip MP4
    [switch]$Force,                                   # redo even if outputs exist
    [switch]$KeepAll,                                 # don't dedupe wav/mp3 copies of the same track
    [string[]]$Exclude,                               # skip any path containing one of these folder names (wildcards ok)
    [switch]$AudioOnly,                               # process audio files only (skip video inputs — no hardsub re-encodes)
    [string]$CandidateOutbox,                         # explicit receipt capture; requires CatalogRoot
    [string]$CatalogRoot,
    [switch]$DryRun
)

$ErrorActionPreference = 'Stop'
$scriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$captureRequested = $PSBoundParameters.ContainsKey('CandidateOutbox') -or $PSBoundParameters.ContainsKey('CatalogRoot')
if ($captureRequested) {
    if ([string]::IsNullOrWhiteSpace($CandidateOutbox) -or [string]::IsNullOrWhiteSpace($CatalogRoot)) {
        throw 'CAPTURE_PATH_PAIR_REQUIRED'
    }
    if ($Engine -eq 'parakeet') { throw 'CAPTURE_ENGINE_UNSUPPORTED' }
    if ($Engine -eq 'whisper' -and $Subs -eq 'en') { throw 'CAPTURE_TRANSLATION_ONLY_UNSUPPORTED' }
}

# ---- locate tools ---------------------------------------------------------
function Resolve-Tool($name) {
    $c = Get-Command $name -ErrorAction SilentlyContinue
    if ($c) { return $c.Source }
    foreach ($p in @("C:\ffmpeg\$name.exe")) { if (Test-Path $p) { return $p } }
    return $null
}
$ffmpeg  = Resolve-Tool ffmpeg
$ffprobe = Resolve-Tool ffprobe
$python  = (Get-Command python -ErrorAction SilentlyContinue).Source
if (-not $ffmpeg)  { throw "ffmpeg not found on PATH (or C:\ffmpeg)." }
if (-not $ffprobe) { throw "ffprobe not found on PATH (or C:\ffmpeg)." }
if (-not $python)  { throw "python not found on PATH." }

function Invoke-CapturePreflight([hashtable]$Payload) {
    # Fixed module and JSON stdin; path strings are never interpolated into code.
    $OutputEncoding = [System.Text.UTF8Encoding]::new($false)
    $raw = ($Payload | ConvertTo-Json -Depth 6 -Compress) | & $python (Join-Path $scriptDir 'transcription_capture.py')
    $exitCode = $LASTEXITCODE
    try { $reply = ($raw -join "`n") | ConvertFrom-Json -ErrorAction Stop }
    catch { throw 'CAPTURE_VALIDATION_FAILED' }
    if ($exitCode -ne 0 -or -not $reply.ok) {
        $code = [string]$reply.error
        if ($code -notmatch '^CAPTURE_[A-Z0-9_]{1,96}$') { $code = 'CAPTURE_VALIDATION_FAILED' }
        throw $code
    }
    return $reply.result
}
if ($captureRequested) {
    $validated = Invoke-CapturePreflight @{ input_path = $Path; catalog_root = $CatalogRoot;
        outbox = $CandidateOutbox; out_dir = $OutDir }
    $Path = $validated.input_path
    $CatalogRoot = $validated.catalog_root
    $CandidateOutbox = $validated.candidate_outbox
}

$AudioExt = @('.wav', '.mp3', '.m4a', '.flac', '.ogg', '.opus', '.aac', '.wma')
$VideoExt = @('.mp4', '.mkv', '.webm', '.mov', '.avi', '.m4v', '.ts')
$ImageExt = @('.jpg', '.jpeg', '.png', '.webp', '.bmp')
$CoverRx  = 'jacket|cover|folder|main|front|thumb|ジャケ|サムネ|イラスト|表紙|メイン'

# ---- collect input files --------------------------------------------------
function Get-CaptureFiles([System.IO.DirectoryInfo]$Directory, [bool]$Recursive, [string[]]$Extensions) {
    # Avoid descending into a private or linked directory before per-file preflight.
    $pending = [System.Collections.Generic.Stack[System.IO.DirectoryInfo]]::new()
    $selected = [System.Collections.Generic.List[System.IO.FileInfo]]::new()
    $pending.Push($Directory)
    while ($pending.Count -gt 0) {
        foreach ($entry in Get-ChildItem -LiteralPath $pending.Pop().FullName) {
            if (($entry.Attributes -band [System.IO.FileAttributes]::ReparsePoint) -ne 0) {
                throw 'CAPTURE_LINKED_PATH_DENIED'
            }
            if ($entry.PSIsContainer) {
                if ($Recursive) {
                    if ($entry.Name.ToLowerInvariant() -in @('owner_private', 'family_private', 'private_tier')) {
                        throw 'CAPTURE_PRIVATE_PATH_DENIED'
                    }
                    $pending.Push($entry)
                }
            } elseif ($Extensions -contains $entry.Extension.ToLowerInvariant()) {
                $selected.Add($entry)
                if ($selected.Count -gt 10000) { throw 'CAPTURE_SELECTED_FILES_INVALID' }
            }
        }
    }
    return $selected.ToArray()
}
if (-not (Test-Path -LiteralPath $Path)) { throw "Path not found: $Path" }
$item = Get-Item -LiteralPath $Path
# cover search must never climb above the run's root (avoids grabbing a sibling
# creator's / DLsite jacket and scanning the whole library per track)
$script:RootBoundary = if ($item.PSIsContainer) { $item.FullName } else { $item.Directory.FullName }
$files = @()
if ($item.PSIsContainer) {
    $gci = @{ LiteralPath = $item.FullName; File = $true }
    if ($Recurse) { $gci.Recurse = $true }
    $exts = if ($AudioOnly) { $AudioExt } else { $AudioExt + $VideoExt }
    if ($captureRequested) { $files = Get-CaptureFiles $item ([bool]$Recurse) $exts }
    else { $files = Get-ChildItem @gci | Where-Object { $exts -contains $_.Extension.ToLower() } }
}
else {
    $files = @($item)
}
$files = $files | Sort-Object FullName
if ($Exclude) { $files = $files | Where-Object { $ff = $_.FullName; -not ($Exclude | Where-Object { $ff -like "*\$_\*" -or $ff -like "*\$_" }) } }
if (-not $files) { throw "No audio/video files found under: $Path" }

# De-dupe: a DLsite work often ships the same track as both wav\ and mp3\.
# Treat files as duplicates if they share a basename AND a grandparent folder
# (the work root), keeping the preferred container.
if (-not $KeepAll) {
    $prio = @{ '.mp3' = 1; '.m4a' = 2; '.flac' = 3; '.opus' = 4; '.ogg' = 5; '.aac' = 6; '.wma' = 7; '.wav' = 8 }
    $fmtDirs = @('mp3', 'wav', 'flac', 'm4a', 'opus', 'ogg', 'aac', 'wma', 'audio')
    $before = $files.Count
    $files = $files | Group-Object {
        # only a twin-set when the file sits in a format-named subfolder (DLsite's mp3\ + wav\); otherwise
        # scope to its own folder so same-named tracks in different creator folders never collide & get dropped
        $scope = if ($_.Directory.Parent -and ($fmtDirs -contains $_.Directory.Name.ToLower())) { $_.Directory.Parent.FullName } else { $_.Directory.FullName }
        "$scope|$([IO.Path]::GetFileNameWithoutExtension($_.Name))"
    } | ForEach-Object {
        $_.Group | Sort-Object { $p = $prio[$_.Extension.ToLower()]; if ($p) { $p } else { 99 } } | Select-Object -First 1
    } | Sort-Object FullName
    if ($files.Count -lt $before) { Write-Host "De-duped $($before - $files.Count) wav/mp3 twin(s) (use -KeepAll to keep both)." -ForegroundColor DarkGray }
}

Write-Host "Found $($files.Count) media file(s). Engine=$Engine Model=$Model Subs=$Subs Background=$Background" -ForegroundColor Cyan
if ($captureRequested) {
    $captureSourceExt = if ($Language -in @('zh', 'cmn')) { 'zh.srt' } else { 'ja.srt' }
    $null = Invoke-CapturePreflight @{ input_path = $Path; catalog_root = $CatalogRoot;
        outbox = $CandidateOutbox; out_dir = $OutDir; source_ext = $captureSourceExt;
        files = @($files | ForEach-Object { $_.FullName }) }
}

# ---- helpers --------------------------------------------------------------
function Test-HasRealVideo([string]$f) {
    # real video = a video stream that is NOT an attached cover picture
    $o = & $ffprobe -v error -select_streams v -show_entries stream=codec_name:stream_disposition=attached_pic -of csv=p=0 -- $f 2>$null
    foreach ($line in $o) {
        $parts = $line -split ','
        if ($parts.Count -ge 2 -and $parts[-1].Trim() -eq '0' -and $parts[0] -notmatch 'mjpeg|png|bmp|gif') { return $true }
    }
    return $false
}

function Get-Duration([string]$f) {
    $d = & $ffprobe -v error -show_entries format=duration -of csv=p=0 -- $f 2>$null
    $val = 0.0
    if ([double]::TryParse(($d | Select-Object -First 1), [System.Globalization.NumberStyles]::Float, [System.Globalization.CultureInfo]::InvariantCulture, [ref]$val) -and $val -gt 0) { return $val }
    return $null
}

function Test-AudioSilent([string]$f) {
    # Muted-source guard: a failed/gated download (e.g. password-locked Twitcasting
    # served without member cookies) yields video + a digital-silence audio track,
    # and Whisper then HALLUCINATES "ご視聴ありがとうございました"/"Thank you for watching"
    # at fixed 30 s intervals for the whole file. Detect it before wasting the GPU.
    # Sample up to 3 min (silence is silent throughout); <= -70 dB mean = silent.
    $o = & $ffmpeg -hide_banner -nostats -ss 0 -t 180 -i $f -map '0:a:0?' -af volumedetect -f null - 2>&1
    $mean = $null; $max = $null
    foreach ($line in $o) {
        if ($line -match 'mean_volume:\s*(-?\d+(?:\.\d+)?)\s*dB') { $mean = [double]$Matches[1] }
        elseif ($line -match 'max_volume:\s*(-?\d+(?:\.\d+)?)\s*dB') { $max = [double]$Matches[1] }
    }
    if ($null -eq $mean) { return $false }                 # no audio stream / unmeasurable -> don't block
    return ($mean -le -70 -and ($null -eq $max -or $max -le -60))
}

function Find-Cover([System.IO.FileInfo]$f) {
    if ($Cover) { return $Cover }
    $base = [IO.Path]::GetFileNameWithoutExtension($f.Name)
    $dir = $f.Directory
    # 1) exact same-basename image next to the audio
    foreach ($e in $ImageExt) {
        $cand = Join-Path $dir.FullName ($base + $e)
        if (Test-Path -LiteralPath $cand) { return $cand }
    }
    # 2) images in the same folder, prefer cover-ish names, else largest
    $local = Get-ChildItem -LiteralPath $dir.FullName -File -ErrorAction SilentlyContinue |
        Where-Object { $ImageExt -contains $_.Extension.ToLower() }
    $pick = $local | Where-Object { $_.Name -match $CoverRx } | Select-Object -First 1
    if (-not $pick) { $pick = $local | Sort-Object Length -Descending | Select-Object -First 1 }
    if ($pick) { return $pick.FullName }
    # 3) climb up to 2 parents (bounded to the run scope, depth-limited, tools excluded)
    $rb = if ($script:RootBoundary) { $script:RootBoundary.TrimEnd('\') } else { $null }
    $up = $dir
    for ($i = 0; $i -lt 2 -and $up.Parent; $i++) {
        $parent = $up.Parent
        if ($rb -and ($parent.FullName.TrimEnd('\').Length -le $rb.Length)) { break }  # at/above run root: stop
        $up = $parent
        $imgs = Get-ChildItem -LiteralPath $up.FullName -File -Recurse -Depth 1 -ErrorAction SilentlyContinue |
            Where-Object { $ImageExt -contains $_.Extension.ToLower() -and $_.FullName -notmatch '\\Sasayaki\\|\\_tools\\' }
        $pick = $imgs | Where-Object { $_.Name -match $CoverRx } | Select-Object -First 1
        if (-not $pick) { $pick = $imgs | Sort-Object Length -Descending | Select-Object -First 1 }
        if ($pick) { return $pick.FullName }
    }
    return $null
}

function New-Style([int]$size, [string]$colourBGR, [int]$marginV) {
    # ASS colour is &HAABBGGRR ; black outline ; bottom-centre (Alignment=2)
    return "FontName=$Font,Fontsize=$size,PrimaryColour=$colourBGR,OutlineColour=&H00000000,BorderStyle=1,Outline=2,Shadow=1,Alignment=2,MarginV=$marginV"
}

# ---- plan: which files need transcription, and to which srt paths ---------
# Sub sidecars are app-generated output -> they belong in the _data mirror (paths.art), not
# beside the creator's media. -OutDir still wins outright (an explicit flat-dir request).
# One batched `paths.py art-batch` call resolves the whole run's mirror paths in a single
# python launch instead of one per file.
$srcLangExt = if ($Language -in @('zh', 'cmn')) { 'zh' } else { 'ja' }    # .zh.srt for Mandarin sources
$mirrorMap = @{}
if (-not $OutDir -and $files.Count -gt 0) {
    $pathsPy = Join-Path $scriptDir 'paths.py'
    $batchOut = $files.FullName | & $python $pathsPy art-batch "$srcLangExt.srt" 'en.srt' --make
    foreach ($line in $batchOut) {
        $parts = $line -split "`t"
        if ($parts.Count -eq 3) { $mirrorMap["$($parts[0])|$($parts[1])"] = $parts[2] }
    }
}
$plan = foreach ($f in $files) {
    $base = [IO.Path]::GetFileNameWithoutExtension($f.Name)
    if ($OutDir) {
        $dir  = (New-Item -ItemType Directory -Force -Path $OutDir).FullName
        $srtJa = Join-Path $dir "$base.$srcLangExt.srt"
        $srtEn = Join-Path $dir "$base.en.srt"
    } else {
        $dir  = $f.Directory.FullName    # .subbed.mp4 / .SILENT.txt still land beside media
        $srtJa = $mirrorMap["$($f.FullName)|$srcLangExt.srt"]
        $srtEn = $mirrorMap["$($f.FullName)|en.srt"]
    }
    $legacyJa = Join-Path $f.Directory.FullName "$base.$srcLangExt.srt"   # transition: an older sibling
    $legacy   = Join-Path $f.Directory.FullName "$base.srt"               # adopt a pre-existing plain transcript as JA/ZH
    if (-not $Force -and -not (Test-Path -LiteralPath $srtJa)) {
        if (Test-Path -LiteralPath $legacyJa) { $srtJa = $legacyJa }
        elseif ((Test-Path -LiteralPath $legacy) -and (Get-Item -LiteralPath $legacy).Length -gt 0) { $srtJa = $legacy }
    }
    if (-not $Force -and -not (Test-Path -LiteralPath $srtEn)) {
        $legacyEn = Join-Path $f.Directory.FullName "$base.en.srt"
        if (Test-Path -LiteralPath $legacyEn) { $srtEn = $legacyEn }
    }
    [pscustomobject]@{
        File   = $f
        Base   = $base
        OutDir = $dir
        SrtJa  = $srtJa      # "SrtJa" name kept for compat; actual ext is $srcLangExt
        SrtEn  = $srtEn
        Mp4    = Join-Path $dir "$base.subbed.mp4"
        Video  = Test-HasRealVideo $f.FullName
        Cover  = $null
    }
}

$wantJa = $Subs -in @('both', 'ja')
$wantEn = $Subs -in @('both', 'en')
if ($Engine -eq 'parakeet') { $wantJa = $true; $wantEn = $false }   # parakeet = English transcript only

# anime-whisper: JA-transcription-specialised fine-tune (ASMR-tuned). Resolve to its
# local CT2 model, force JA, and produce the JA track only — its translate task is
# unvalidated, so EN stays a separate large-v3 pass.
if ($Engine -eq 'animewhisper') {
    if (-not $PSBoundParameters.ContainsKey('Model') -or $Model -eq 'large-v3') {
        $Model = Join-Path $scriptDir 'models\anime-whisper-ct2'
    }
    if (-not (Test-Path -LiteralPath (Join-Path $Model 'model.bin'))) {
        throw "anime-whisper CT2 model not found at '$Model'. Build it: python `"$scriptDir\convert_anime_whisper.py`""
    }
    if ($Language -in @('', 'auto')) { $Language = 'ja' }
    if ($wantEn) { Write-Host "(anime-whisper = JA transcript only; EN translation skipped — run large-v3 for EN)" -ForegroundColor DarkGray }
    $wantJa = $true; $wantEn = $false
}

# items needing an ASR run
$toRun = @()
foreach ($p in $plan) {
    $needJa = $wantJa -and ($Force -or -not (Test-Path -LiteralPath $p.SrtJa) -or (Get-Item -LiteralPath $p.SrtJa).Length -eq 0)
    $needEn = $wantEn -and ($Force -or -not (Test-Path -LiteralPath $p.SrtEn) -or (Get-Item -LiteralPath $p.SrtEn).Length -eq 0)
    if ($needJa -or $needEn) {
        if (Test-AudioSilent $p.File.FullName) {
            Write-Host "SKIP (silent source — muted/failed download, NOT transcribing to avoid hallucination): $($p.Base)" -ForegroundColor Red
            "Silent audio (mean <= -70 dB) detected $(Get-Date -Format s). Source has no usable audio — re-download with valid auth, then delete this marker and re-run." |
                Set-Content -LiteralPath (Join-Path $p.OutDir "$($p.Base).SILENT.txt") -Encoding utf8
            continue
        }
        $toRun += [pscustomobject]@{ input = $p.File.FullName
            srt_transcribe = if ($needJa) { $p.SrtJa } else { $null }
            srt_translate  = if ($needEn) { $p.SrtEn } else { $null } }
    }
}
if ($captureRequested) {
    $captureCount = @($toRun | Where-Object { $_.srt_transcribe }).Count
    $captureSkipped = @($files).Count - $captureCount
    Write-Host "Candidate capture: $captureCount transcription(s) scheduled; $captureSkipped file(s) skipped/no new candidate."
    if ($toRun.Count -gt 0 -and $captureCount -eq 0) { throw 'CAPTURE_NO_PENDING_TRANSCRIPTION' }
}

if ($DryRun) {
    Write-Host "`n--- DRY RUN ---" -ForegroundColor Yellow
    foreach ($p in $plan) {
        $cov = Find-Cover $p.File
        Write-Host "`n$($p.File.Name)"
        Write-Host "  video-input : $($p.Video)"
        Write-Host "  cover       : $(if($cov){$cov}else{'(none -> '+$Background+' fallback)'})"
        Write-Host "  ja.srt      : $($p.SrtJa)  exists=$([bool](Test-Path -LiteralPath $p.SrtJa))"
        Write-Host "  en.srt      : $($p.SrtEn)  exists=$([bool](Test-Path -LiteralPath $p.SrtEn))"
        Write-Host "  out mp4     : $($p.Mp4)"
    }
    Write-Host "`nWould transcribe $($toRun.Count) file(s)." -ForegroundColor Yellow
    return
}

# ---- run ASR (one model load for the whole batch) -------------------------
if ($toRun.Count -gt 0) {
    if ($captureRequested) {
        try { $null = [System.IO.Directory]::CreateDirectory($CandidateOutbox) }
        catch { throw 'CAPTURE_OUTBOX_UNAVAILABLE' }
        $null = Invoke-CapturePreflight @{ input_path = $Path; catalog_root = $CatalogRoot;
            outbox = $CandidateOutbox; out_dir = $OutDir }
    }
    $lang = if ($Language -in @('', 'auto')) { $null } else { $Language }
    $cfg = [ordered]@{
        model        = $Model
        device       = $Device
        compute_type = $Compute
        language     = $lang
        tasks        = @(if ($wantJa) { 'transcribe' }; if ($wantEn -and $Engine -eq 'whisper') { 'translate' })
        vad          = (-not $NoVad)
        word_timestamps = [bool]$WordTimestamps
        items        = $toRun
    }
    if ($captureRequested) {
        $cfg['candidate_outbox'] = $CandidateOutbox
        $cfg['catalog_root'] = $CatalogRoot
    }
    $configTemp = if ($captureRequested) { [System.IO.Path]::GetTempPath() } else { $env:TEMP }
    $cfgPath = Join-Path $configTemp ("fwcfg_" + [guid]::NewGuid().ToString('N') + ".json")
    ($cfg | ConvertTo-Json -Depth 6) | Set-Content -LiteralPath $cfgPath -Encoding utf8
    $helper = if ($Engine -eq 'parakeet') { 'parakeet_transcribe.py' } else { 'fw_transcribe.py' }
    Write-Host "`nTranscribing $($toRun.Count) file(s) with $Engine ($helper)..." -ForegroundColor Cyan
    & $python (Join-Path $scriptDir $helper) $cfgPath
    if ($LASTEXITCODE -ne 0) {
        if ($captureRequested) { Write-Host 'Candidate capture incomplete; already-spooled receipts are retained.' }
        Remove-Item $cfgPath -Force -EA SilentlyContinue; throw "ASR helper failed (exit $LASTEXITCODE)."
    }
    Remove-Item $cfgPath -Force -EA SilentlyContinue
}
else {
    Write-Host "All requested subtitles already exist (use -Force to redo)." -ForegroundColor DarkGray
}

if ($SubsOnly) { Write-Host "`nSubsOnly: done (no video built)." -ForegroundColor Green; return }

# ---- burn MP4 -------------------------------------------------------------
$styleJa = New-Style $FontSize '&H00FFFFFF' ([int]($FontSize * 3.2) + 24)   # white, top of the pair
$styleEn = New-Style $FontSize '&H0000E5FF' 28                              # gold, bottom
$styleSolo = New-Style $FontSize '&H00FFFFFF' 28

$ok = 0; $skip = 0; $fail = 0
foreach ($p in $plan) {
    if ((Test-Path -LiteralPath $p.Mp4) -and -not $Force) { Write-Host "skip (exists): $($p.Base).subbed.mp4" -ForegroundColor DarkGray; $skip++; continue }

    $haveJa = $wantJa -and (Test-Path -LiteralPath $p.SrtJa) -and ((Get-Item -LiteralPath $p.SrtJa).Length -gt 0)
    $haveEn = $wantEn -and (Test-Path -LiteralPath $p.SrtEn) -and ((Get-Item -LiteralPath $p.SrtEn).Length -gt 0)
    if (-not ($haveJa -or $haveEn)) { Write-Host "skip (no subs): $($p.Base)" -ForegroundColor Yellow; $skip++; continue }

    # stage subs in a temp dir with ASCII names so the ffmpeg subtitles filter
    # doesn't choke on spaces / colons / unicode in the real path
    $tmp = Join-Path $env:TEMP ("sub_" + [guid]::NewGuid().ToString('N'))
    New-Item -ItemType Directory -Path $tmp | Out-Null
    try {
        $subFilters = ''
        if ($haveEn) { Copy-Item -LiteralPath $p.SrtEn -Destination (Join-Path $tmp 'en.srt') -Force
                       $st = if ($haveJa) { $styleEn } else { $styleSolo }
                       $subFilters += ",subtitles=en.srt:force_style='$st'" }
        if ($haveJa) { Copy-Item -LiteralPath $p.SrtJa -Destination (Join-Path $tmp 'ja.srt') -Force
                       $st = if ($haveEn) { $styleJa } else { $styleSolo }
                       $subFilters += ",subtitles=ja.srt:force_style='$st'" }

        $W = $Width - ($Width % 2); $H = $Height - ($Height % 2)
        $cover = if (-not $p.Video) { Find-Cover $p.File } else { $null }
        $dur = if (-not $p.Video) { Get-Duration $p.File.FullName } else { $null }
        $tArgs = if ($dur) { @('-t', $dur.ToString([System.Globalization.CultureInfo]::InvariantCulture)) } else { @() }
        $ffargs = @('-y', '-hide_banner', '-loglevel', 'warning', '-stats')

        if ($p.Video) {
            # real video input: burn straight onto its frames (drop leading comma)
            $vf = "setsar=1$subFilters"
            $ffargs += @('-i', $p.File.FullName, '-vf', $vf,
                '-c:v', 'libx264', '-preset', 'veryfast', '-crf', '20', '-pix_fmt', 'yuv420p',
                '-c:a', 'aac', '-b:a', '192k', '-movflags', '+faststart')
        }
        elseif ($Background -eq 'cover' -and $cover) {
            $base = "[0:v]scale=${W}:${H}:force_original_aspect_ratio=decrease,pad=${W}:${H}:(ow-iw)/2:(oh-ih)/2,setsar=1"
            $fc = "$base$subFilters[v]"
            $ffargs += @('-loop', '1', '-framerate', '4', '-i', $cover, '-i', $p.File.FullName,
                '-filter_complex', $fc, '-map', '[v]', '-map', '1:a',
                '-c:v', 'libx264', '-preset', 'veryfast', '-tune', 'stillimage', '-crf', '23',
                '-pix_fmt', 'yuv420p', '-c:a', 'aac', '-b:a', '192k', '-shortest', '-movflags', '+faststart')
        }
        elseif ($Background -eq 'waveform') {
            $base = "color=c=black:s=${W}x${H}:r=15[bg];[0:a]showwaves=s=${W}x${H}:mode=cline:rate=15:colors=0x4FC3F7[wf];[bg][wf]overlay=format=auto"
            $fc = "$base$subFilters[v]"
            $ffargs += @('-i', $p.File.FullName, '-filter_complex', $fc, '-map', '[v]', '-map', '0:a',
                '-c:v', 'libx264', '-preset', 'veryfast', '-crf', '23',
                '-pix_fmt', 'yuv420p', '-c:a', 'aac', '-b:a', '192k', '-shortest', '-movflags', '+faststart')
        }
        else {
            # solid black background
            $base = "[0:v]setsar=1"
            $fc = "$base$subFilters[v]"
            $ffargs += @('-f', 'lavfi', '-i', "color=c=black:s=${W}x${H}:r=10", '-i', $p.File.FullName,
                '-filter_complex', $fc, '-map', '[v]', '-map', '1:a',
                '-c:v', 'libx264', '-preset', 'veryfast', '-tune', 'stillimage', '-crf', '23',
                '-pix_fmt', 'yuv420p', '-c:a', 'aac', '-b:a', '192k', '-shortest', '-movflags', '+faststart')
        }

        $ffargs += $tArgs          # bound audio-only outputs to the audio length
        $ffargs += $p.Mp4

        Write-Host "burning: $($p.Base).subbed.mp4  (cover=$([bool]$cover) ja=$haveJa en=$haveEn)" -ForegroundColor Cyan
        Push-Location $tmp
        try { & $ffmpeg @ffargs } finally { Pop-Location }
        if ($LASTEXITCODE -ne 0 -or -not (Test-Path -LiteralPath $p.Mp4)) { Write-Host "  FAILED" -ForegroundColor Red; $fail++ }
        else { $ok++ }
    }
    finally {
        Remove-Item -LiteralPath $tmp -Recurse -Force -ErrorAction SilentlyContinue
    }
}

Write-Host "`nDone. Built=$ok  Skipped=$skip  Failed=$fail" -ForegroundColor Green
