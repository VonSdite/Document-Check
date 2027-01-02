@setlocal DisableDelayedExpansion & set "DOCUMENTCHECK_UPDATE_SCRIPT=%~f0" & pwsh.exe -NoLogo -NoProfile -NonInteractive -Command "$source = [IO.File]::ReadAllText($env:DOCUMENTCHECK_UPDATE_SCRIPT); $body = $source.Split(('###' + ' UPDATE PAYLOAD ###'), 2, [StringSplitOptions]::None)[1]; & ([scriptblock]::Create($body))" && exit /b 0 || exit /b 1

### UPDATE PAYLOAD ###
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
$base = [IO.Path]::GetDirectoryName([IO.Path]::GetFullPath($env:DOCUMENTCHECK_UPDATE_SCRIPT))
$project = 'Document-Check-master'
$install = [IO.Path]::Combine($base, $project)
$staging = [IO.Path]::Combine($base, '.document-check-' + [guid]::NewGuid().ToString('N'))
$archive = [IO.Path]::Combine($staging, 'source.zip')
$sourceRoot = [IO.Path]::Combine($staging, $project)
$url = 'https://codeload.github.com/VonSdite/Document-Check/zip/refs/heads/master'
$localNames = [Collections.Generic.HashSet[string]]::new(
    [string[]]@('extensions', 'instance', 'config.yaml', '.env', '.git', '.venv', 'venv', 'tmp', 'uploads', 'config.local.json'),
    [StringComparer]::OrdinalIgnoreCase
)
$createdStage = $false
$written = 0
$phase = '准备暂存目录'
$result = 0

function Get-UpdateAttributes([string]$Path) {
    try { return [IO.File]::GetAttributes($Path) }
    catch [IO.FileNotFoundException] { return $null }
    catch [IO.DirectoryNotFoundException] { return $null }
}

function Assert-UpdatePath([string]$Path, [bool]$Directory) {
    $flags = Get-UpdateAttributes $Path
    if ($null -eq $flags) { return }
    if ($flags -band [IO.FileAttributes]::ReparsePoint) {
        throw "路径包含重解析点，请检查 $Path"
    }
    if ([bool]($flags -band [IO.FileAttributes]::Directory) -ne $Directory) {
        throw "文件与目录类型冲突，请检查 $Path"
    }
}

function Get-UpdateChild([string]$Parent, [string]$Relative) {
    $path = [IO.Path]::GetFullPath([IO.Path]::Combine($Parent, $Relative))
    $prefix = [IO.Path]::TrimEndingDirectorySeparator($Parent) + [IO.Path]::DirectorySeparatorChar
    if (!$path.StartsWith($prefix, [StringComparison]::OrdinalIgnoreCase)) {
        throw '文件路径越界。'
    }
    return $path
}

function Assert-InstallTarget([string]$Relative, [bool]$Directory) {
    Assert-UpdatePath $install $true
    $target = Get-UpdateChild $install $Relative
    $parent = [IO.Path]::GetDirectoryName($target)
    while (![string]::Equals($parent, $install, [StringComparison]::OrdinalIgnoreCase)) {
        Assert-UpdatePath $parent $true
        $parent = [IO.Path]::GetDirectoryName($parent)
    }
    Assert-UpdatePath $target $Directory
}

function Read-UpdatePlan([IO.Compression.ZipArchive]$Zip) {
    $paths = [Collections.Generic.Dictionary[string, bool]]::new([StringComparer]::OrdinalIgnoreCase)
    $files = [Collections.Generic.List[object]]::new()
    $size = 0L
    if ($Zip.Entries.Count -gt 100000) { throw '压缩包条目过多。' }
    foreach ($entry in $Zip.Entries) {
        $path = $entry.FullName.Replace('\', '/')
        $isFolder = $path.EndsWith('/')
        if ($isFolder) { $path = $path.Substring(0, $path.Length - 1) }
        $parts = $path.Split('/')
        if ($parts[0] -cne $project -or ($parts.Length -eq 1 -and !$isFolder)) {
            throw "压缩包应仅包含顶层目录 $project/。"
        }
        foreach ($part in $parts) {
            if (!$part -or $part -match '[\x00-\x1F<>:"|?*]|[. ]$|~[0-9]+(\.|$)' -or
                $part -match '^(CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|COM[0-9¹²³]|LPT[0-9¹²³]) *(\.|$)') {
                throw '压缩包含有危险路径、设备名或短文件名别名。'
            }
        }
        $mode = ($entry.ExternalAttributes -shr 16) -band 0xf000
        if (($entry.ExternalAttributes -band 0x400) -or $mode -notin @(0, 0x4000, 0x8000) -or
            (!$isFolder -and ($mode -eq 0x4000 -or ($entry.ExternalAttributes -band 0x10))) -or
            ($isFolder -and ($entry.Length -or $mode -eq 0x8000))) {
            throw '压缩包含有链接、特殊文件或异常目录。'
        }
        if ($parts.Length -eq 1 -or $localNames.Contains($parts[1])) { continue }
        $relative = ''
        for ($i = 1; $i -lt $parts.Length; $i++) {
            $relative = [IO.Path]::Combine($relative, $parts[$i])
            $folder = $i -lt $parts.Length - 1 -or $isFolder
            if ($paths.ContainsKey($relative)) {
                if (!$paths[$relative] -or !$folder) { throw "压缩包文件重复或路径冲突 $relative" }
            } else {
                $paths.Add($relative, $folder)
            }
        }
        if (!$isFolder) {
            $size += $entry.Length
            if ($size -gt 2GB) { throw '压缩包展开大小超过 2 GiB。' }
            $files.Add([pscustomobject]@{ Relative = $relative; Entry = $entry })
        }
    }
    foreach ($name in @('run.py', 'pyproject.toml', 'uv.lock', 'app/bootstrap/factory.py')) {
        $required = $name.Replace('/', [IO.Path]::DirectorySeparatorChar)
        if (!$paths.ContainsKey($required) -or $paths[$required]) {
            throw "压缩包缺少主程序文件 $name"
        }
    }
    return [pscustomobject]@{ Paths = $paths; Files = $files }
}

function Expand-UpdateFiles($Plan) {
    # 逐块核对 ZIP 中央目录记录的长度和 CRC，限制实际写入量。
    Add-Type -TypeDefinition @'
using System;
using System.IO;
using System.IO.Compression;

public static class CheckedZipEntry {
    private static readonly uint[] Table = new uint[256];

    static CheckedZipEntry() {
        for (uint i = 0; i < Table.Length; i++) {
            uint value = i;
            for (int bit = 0; bit < 8; bit++)
                value = (value >> 1) ^ ((value & 1) == 1 ? 0xedb88320u : 0u);
            Table[i] = value;
        }
    }

    public static void Extract(ZipArchiveEntry entry, string target, byte[] buffer) {
        long remaining = entry.Length;
        uint crc = 0xffffffffu;
        using (var input = entry.Open())
        using (var output = new FileStream(target, FileMode.CreateNew, FileAccess.Write)) {
            int count;
            while ((count = input.Read(buffer, 0, buffer.Length)) != 0) {
                remaining -= count;
                if (remaining < 0) throw new InvalidDataException("ZIP 条目超出声明长度。");
                for (int i = 0; i < count; i++)
                    crc = (crc >> 8) ^ Table[(crc ^ buffer[i]) & 255];
                output.Write(buffer, 0, count);
            }
        }
        if (remaining != 0 || ~crc != entry.Crc32)
            throw new InvalidDataException("ZIP 长度或 CRC 校验失败。");
    }
}
'@
    $buffer = [byte[]]::new(81920)
    [void][IO.Directory]::CreateDirectory($sourceRoot)
    foreach ($pair in $Plan.Paths.GetEnumerator()) {
        if ($pair.Value) {
            [void][IO.Directory]::CreateDirectory((Get-UpdateChild $sourceRoot $pair.Key))
        }
    }
    foreach ($item in $Plan.Files) {
        $file = Get-UpdateChild $sourceRoot $item.Relative
        [CheckedZipEntry]::Extract($item.Entry, $file, $buffer)
    }
}

try {
    Assert-UpdatePath $base $true
    if ($null -ne (Get-UpdateAttributes $staging)) { throw '暂存路径已占用。' }
    [void][IO.Directory]::CreateDirectory($staging)
    $createdStage = $true
    $env:TMPDIR = $env:TMP = $env:TEMP = $staging
    $phase = '下载'
    Write-Host "正在下载主程序到独立暂存目录…"
    if ($env:DOCUMENTCHECK_UPDATE_ZIP) {
        [IO.File]::Copy([IO.Path]::GetFullPath($env:DOCUMENTCHECK_UPDATE_ZIP), $archive, $false)
    } else {
        Invoke-WebRequest -Uri $url -OutFile $archive -TimeoutSec 300
    }
    $phase = '校验压缩包'
    $zip = [IO.Compression.ZipFile]::OpenRead($archive)
    try {
        $plan = Read-UpdatePlan $zip
        $phase = '解压到暂存目录'
        Expand-UpdateFiles $plan
    } finally {
        $zip.Dispose()
    }

    $phase = '检查安装目录'
    Assert-UpdatePath $install $true
    $extensions = Get-UpdateChild $install 'extensions'
    $flags = Get-UpdateAttributes $extensions
    if ($null -ne $flags -and (
        ($flags -band [IO.FileAttributes]::ReparsePoint) -or !($flags -band [IO.FileAttributes]::Directory))) {
        Write-Warning "本地 extensions 是普通文件或重解析点，已原地保留。请人工核对 $extensions"
    }
    foreach ($pair in $plan.Paths.GetEnumerator()) {
        Assert-InstallTarget $pair.Key $pair.Value
    }
    $phase = '合并主程序'
    [void][IO.Directory]::CreateDirectory($install)
    foreach ($pair in $plan.Paths.GetEnumerator()) {
        if ($pair.Value) {
            Assert-InstallTarget $pair.Key $true
            [void][IO.Directory]::CreateDirectory((Get-UpdateChild $install $pair.Key))
        }
    }
    foreach ($item in $plan.Files) {
        $relative = $item.Relative
        $source = Get-UpdateChild $sourceRoot $relative
        $target = Get-UpdateChild $install $relative
        Assert-InstallTarget $relative $false
        # 暂存文件与安装目录位于同一卷，逐文件替换，保留旧文件的其他硬链接。
        [IO.File]::Move($source, $target, $true)
        $written++
    }
} catch {
    $result = 1
    Write-Host "更新失败，阶段为「$phase」。$($_.Exception.Message)" -ForegroundColor Red
    if ($written) {
        Write-Host "已写入部分主程序文件（$written 个），请排除故障后重新运行。"
    } else {
        Write-Host '尚未写入主程序文件。'
    }
    Write-Host '本地扩展原地保留。'
} finally {
    if ($createdStage) {
        try {
            $actual = (Resolve-Path -LiteralPath $staging -ErrorAction Stop).ProviderPath
            if (![string]::Equals($actual, $staging, [StringComparison]::OrdinalIgnoreCase) -or
                ![string]::Equals([IO.Path]::GetDirectoryName($actual), $base, [StringComparison]::OrdinalIgnoreCase) -or
                [IO.Path]::GetFileName($actual) -cnotmatch '^\.document-check-[a-f0-9]{32}$') {
                throw '暂存路径校验失败。'
            }
            Assert-UpdatePath $base $true
            Assert-UpdatePath $actual $true
            Remove-Item -LiteralPath $actual -Force -Recurse
        } catch {
            $result = 1
            Write-Host "清理暂存目录失败，已写入 $written 个主程序文件。请人工核对 $staging" -ForegroundColor Red
        }
    }
}
if (!$result) {
    Write-Host "主程序已更新到 $install" -ForegroundColor Green
    Write-Host "已原地保留本地扩展 $extensions 。插件由管理员单独安装和升级。"
}
if (!$env:DOCUMENTCHECK_UPDATE_NO_PAUSE -and ![Console]::IsInputRedirected) {
    Write-Host '按任意键退出。'
    [void][Console]::ReadKey($true)
}
exit $result
