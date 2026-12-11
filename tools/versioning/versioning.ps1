
param(
    [Parameter(Mandatory = $true)]
    [ValidateSet("setup", "commit-msg", "post-commit", "repair-note", "pre-push")]
    [string]$Action
)

$ErrorActionPreference = "Stop"

function Invoke-Git {
    param([string[]]$GitArgs)

    $result = & git @GitArgs 2>&1

    if ($LASTEXITCODE -ne 0) {
        throw "Git command failed: git $($GitArgs -join ' ')`n$result"
    }

    return $result
}

function Get-GitPath {
    return (Invoke-Git @("rev-parse", "--git-path", "versioning-pending") |
        Select-Object -First 1).ToString().Trim()
}

function Get-RepositoryRoot {
    return (Invoke-Git @("rev-parse", "--show-toplevel") |
        Select-Object -First 1).ToString().Trim()
}

function Get-Note {
    param([string]$Commit)

    $result = & git notes --ref=release-type show $Commit 2>$null

    if ($LASTEXITCODE -ne 0) {
        return $null
    }

    return ($result -join "`n").Trim()
}

function Save-Note {
    param(
        [string]$Commit,
        [string]$Type
    )

    if ($Type -notin @("patch", "minor", "major")) {
        throw "Invalid release type: $Type"
    }

    Invoke-Git @(
        "notes",
        "--ref=release-type",
        "add",
        "-f",
        "-m",
        $Type,
        $Commit
    ) | Out-Null
}

function Select-CommitType {
    $pending = Get-GitPath

    Write-Host ""
    Write-Host "Select commit type:"
    Write-Host "1. Patch  - Bug fixes and small corrections"
    Write-Host "2. Minor  - New features and improvements"
    Write-Host "3. Major  - Breaking changes"
    Write-Host ""

    while ($true) {
        $choice = Read-Host "Enter 1, 2 or 3"

        $type = switch ($choice) {
            "1" { "patch" }
            "2" { "minor" }
            "3" { "major" }
            default { $null }
        }

        if ($type) {
            Set-Content -LiteralPath $pending -Value $type -NoNewline
            Write-Host "Selected: $type" -ForegroundColor Green
            return
        }

        Write-Host "Invalid selection. Try again." -ForegroundColor Yellow
    }
}

function Complete-Commit {
    $pending = Get-GitPath

    if (-not (Test-Path -LiteralPath $pending)) {
        throw "Commit type not found. Commit cannot be accepted."
    }

    $type = (Get-Content -LiteralPath $pending -Raw).Trim()

    if ($type -notin @("patch", "minor", "major")) {
        throw "Invalid pending commit type."
    }

    $commit = (Invoke-Git @("rev-parse", "HEAD") |
        Select-Object -First 1).ToString().Trim()

    Save-Note -Commit $commit -Type $type

    Remove-Item -LiteralPath $pending -Force

    Write-Host "Commit type '$type' saved." -ForegroundColor Green
}

function Repair-CommitNote {
    $pending = Get-GitPath

    if (-not (Test-Path -LiteralPath $pending)) {
        throw "No pending commit type found."
    }

    Complete-Commit
}

function Setup-Versioning {
    $root = Get-RepositoryRoot
    $hooks = Join-Path $root "tools/versioning/hooks"

    if (-not (Test-Path -LiteralPath $hooks)) {
        throw "Hooks directory not found: $hooks"
    }

    $hooks = (Resolve-Path -LiteralPath $hooks).Path

    Invoke-Git @(
        "config",
        "core.hooksPath",
        $hooks
    ) | Out-Null

    Invoke-Git @(
        "config",
        "notes.rewriteRef",
        "refs/notes/release-type"
    ) | Out-Null

    $refspec = "+refs/notes/release-type:refs/notes/release-type"

    $existing = Invoke-Git @(
        "config",
        "--get-all",
        "remote.origin.fetch"
    )

    if ($refspec -notin $existing) {
        Invoke-Git @(
            "config",
            "--add",
            "remote.origin.fetch",
            $refspec
        ) | Out-Null
    }

    Write-Host ""
    Write-Host "Versioning setup completed." -ForegroundColor Green
    Write-Host "Hooks path: $hooks"
    Write-Host "Notes refspec configured."
}

function Test-Push {
    $inputText = [Console]::In.ReadToEnd()

    if (-not $inputText.Trim()) {
        return
    }

    $allCommits = [System.Collections.Generic.HashSet[string]]::new()

    foreach ($line in ($inputText -split "`r?`n")) {
        if (-not $line.Trim()) {
            continue
        }

        $parts = $line.Trim() -split '\s+'

        if ($parts.Count -lt 4) {
            continue
        }

        $localSha = $parts[1]
        $remoteSha = $parts[3]

        if ($localSha -match '^0+$') {
            continue
        }

        if ($remoteSha -match '^0+$') {
            $baseline = & git rev-parse --verify "v1.0.0^{commit}" 2>$null

            if ($LASTEXITCODE -ne 0) {
                throw "Initial baseline tag v1.0.0 was not found."
            }

            $commits = Invoke-Git @(
                "rev-list",
                "--reverse",
                $localSha,
                "^$($baseline.ToString().Trim())"
            )
        }
        else {
            $commits = Invoke-Git @(
                "rev-list",
                "--reverse",
                $localSha,
                "^$remoteSha"
            )
        }

        foreach ($commit in $commits) {
            $commit = $commit.ToString().Trim()

            if ($commit) {
                [void]$allCommits.Add($commit)
            }
        }
    }

    if ($allCommits.Count -eq 0) {
        return
    }

    Write-Host ""
    Write-Host "Checking commit metadata..."

    foreach ($commit in $allCommits) {
        $type = Get-Note $commit

        if ($type -notin @("patch", "minor", "major")) {
            throw "Commit $commit has missing or invalid release type. Push blocked."
        }
    }

    Write-Host "All commits have valid release types." -ForegroundColor Green

    $remoteNotes = & git ls-remote --exit-code origin refs/notes/release-type 2>$null
    $remoteNotesExists = ($LASTEXITCODE -eq 0)

    if ($remoteNotesExists) {
        Invoke-Git @(
            "fetch",
            "origin",
            "+refs/notes/release-type:refs/notes/remote-release-type"
        ) | Out-Null

        $localNotes = & git show-ref --verify --quiet refs/notes/release-type
        $localNotesExists = ($LASTEXITCODE -eq 0)

        if ($localNotesExists) {
            Invoke-Git @(
                "notes",
                "--ref=release-type",
                "merge",
                "refs/notes/remote-release-type"
            ) | Out-Null
        }
        else {
            Invoke-Git @(
                "update-ref",
                "refs/notes/release-type",
                "refs/notes/remote-release-type"
            ) | Out-Null
        }
    }

    Write-Host "Pushing release metadata..."

    $previousValue = $env:VERSIONING_PUSHING_NOTES

    try {
        $env:VERSIONING_PUSHING_NOTES = "1"

        Invoke-Git @(
            "push",
            "origin",
            "refs/notes/release-type:refs/notes/release-type"
        ) | Out-Null
    }
    finally {
        $env:VERSIONING_PUSHING_NOTES = $previousValue
    }

    Write-Host "Release metadata pushed successfully." -ForegroundColor Green
}

try {
    switch ($Action) {
        "setup" {
            Setup-Versioning
        }

        "commit-msg" {
            Select-CommitType
        }

        "post-commit" {
            Complete-Commit
        }

        "repair-note" {
            Repair-CommitNote
        }

        "pre-push" {
            if ($env:VERSIONING_PUSHING_NOTES -ne "1") {
                Test-Push
            }
        }
    }
}
catch {
    Write-Host ""
    Write-Host $_ -ForegroundColor Red
    exit 1
}
