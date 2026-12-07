<#
.SYNOPSIS
    Compare deux quantifications du juge PII sur un échantillon identique.

.DESCRIPTION
    Les deux modèles ne tiennent pas simultanément en mémoire (37,8 Go + 22,1 Go),
    donc les passes sont séquentielles : charger -> juger -> décharger -> charger
    l'autre -> juger -> comparer.

    L'échantillon est déterministe (même --sample/--seed => mêmes findings), ce
    qui rend les deux passes réellement comparables malgré l'heure d'écart.

    Aucune écriture en base : les deux passes sont en dry-run, seuls les journaux
    JSONL sont produits.

.EXAMPLE
    .\bench_q4_vs_q8.ps1
    .\bench_q4_vs_q8.ps1 -Sample 40 -Seed 7
#>
[CmdletBinding()]
param(
    [int]$Sample = 80,
    [int]$Seed = 1234,
    [string]$ModelA = "qwen3.6-35b-a3b-instruct-pure@q8_0",
    [string]$ModelB = "qwen3.6-35b-a3b-instruct-pure@q4_k_m",
    [int]$ContextLength = 8192,
    [int]$Timeout = 600
)

$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot
New-Item -ItemType Directory -Force -Path "out" | Out-Null

function Invoke-JudgePass {
    param([string]$ModelKey, [string]$Tag)

    Write-Host "`n=== $Tag : $ModelKey ===" -ForegroundColor Cyan

    Write-Host "[1/4] déchargement des modèles en mémoire..."
    lms unload --all 2>&1 | Out-Null

    Write-Host "[2/4] chargement (peut prendre plusieurs minutes)..."
    # Pas de --gpu : LM Studio choisit le ratio d'offload optimal. Forcer "max"
    # échouerait sur le q8 (37,8 Go pour 24 Go de VRAM).
    lms load $ModelKey --context-length $ContextLength --parallel 1 -y

    Write-Host "[3/4] vérification que le modèle répond..."
    $ids = (Invoke-RestMethod "http://127.0.0.1:1234/v1/models" -TimeoutSec 30).data.id
    if ($ids -notcontains $ModelKey) {
        throw "Le modèle '$ModelKey' n'est pas servi. Modèles exposés : $($ids -join ', ')"
    }

    $out = "out\sample-$Tag.jsonl"
    Remove-Item $out -ErrorAction SilentlyContinue
    Write-Host "[4/4] jugement de $Sample findings -> $out"

    $sw = [System.Diagnostics.Stopwatch]::StartNew()
    python fp_judge.py --model $ModelKey --sample $Sample --seed $Seed `
        --concurrency 1 --timeout $Timeout --out $out
    $sw.Stop()

    $n = if (Test-Path $out) { (Get-Content $out | Measure-Object -Line).Lines } else { 0 }
    Write-Host ("=> {0} : {1} verdicts en {2:n0} s ({3:n1} s/finding)" -f `
            $Tag, $n, $sw.Elapsed.TotalSeconds, ($(if ($n) { $sw.Elapsed.TotalSeconds / $n } else { 0 }))) `
        -ForegroundColor Green

    [pscustomobject]@{
        Tag = $Tag; Model = $ModelKey; Verdicts = $n
        Seconds = [math]::Round($sw.Elapsed.TotalSeconds)
        SecPerFinding = if ($n) { [math]::Round($sw.Elapsed.TotalSeconds / $n, 1) } else { $null }
    }
}

$results = @()
$results += Invoke-JudgePass -ModelKey $ModelA -Tag "q8"
$results += Invoke-JudgePass -ModelKey $ModelB -Tag "q4"

Write-Host "`n=== Vitesse ===" -ForegroundColor Cyan
$results | Format-Table -AutoSize

Write-Host "=== Accord des verdicts ===" -ForegroundColor Cyan
python compare_runs.py "out\sample-q8.jsonl" "out\sample-q4.jsonl"

Write-Host "`nTerminé. Journaux : out\sample-q8.jsonl et out\sample-q4.jsonl" -ForegroundColor Green
