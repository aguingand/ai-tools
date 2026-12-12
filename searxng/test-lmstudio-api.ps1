# Tests LM Studio's API with the searxng + fetch tools from mcp.json.
# Uses the LM_API_TOKEN user environment variable (never printed).
# Tests whichever model is currently loaded (falls back to qwen3.5-9b).
$t = [Environment]::GetEnvironmentVariable('LM_API_TOKEN', 'User')
if (-not $t) { Write-Host 'LM_API_TOKEN is not set. Run: setx LM_API_TOKEN "your-token"'; exit 1 }
$h = @{ Authorization = "Bearer $t" }

$loaded = (Invoke-RestMethod http://localhost:1234/api/v0/models -Headers $h).data | Where-Object { $_.state -eq 'loaded' -and $_.type -ne 'embeddings' } | Select-Object -First 1
$model = if ($loaded) { $loaded.id } else { 'qwen3.5-9b' }
Write-Host "Model: $model"

# 1) Raw speed (no tools): prose and code, since speculative decoding (MTP) helps code far more
$speedTests = [ordered]@{
  'prose' = 'Explain in about 150 words how a mixture-of-experts language model works.'
  'code'  = 'Write a Python function that parses an Apache access log line with a regex and returns a dict. Code only, no explanation.'
}
foreach ($name in $speedTests.Keys) {
  $b1 = @{ model = $model; messages = @(@{ role = 'user'; content = $speedTests[$name] }); max_tokens = 400; temperature = 0.3 } | ConvertTo-Json -Depth 5
  $sw = [Diagnostics.Stopwatch]::StartNew()
  $r1 = Invoke-RestMethod http://localhost:1234/api/v0/chat/completions -Method Post -ContentType 'application/json' -Headers $h -Body $b1 -TimeoutSec 280
  if ($r1.stats.tokens_per_second) { $line = ('Speed ({0}): {1:N1} tok/s, first token {2:N2}s' -f $name, $r1.stats.tokens_per_second, $r1.stats.time_to_first_token) }
  else { $line = ('Approx speed ({0}): {1:N1} tok/s' -f $name, ($r1.usage.completion_tokens / $sw.Elapsed.TotalSeconds)) }
  # Speculative decoding stats, when LM Studio reports them (field names vary by version)
  $draft = $r1.stats.PSObject.Properties | Where-Object { $_.Name -match 'draft|accept|speculative' } | ForEach-Object { "$($_.Name)=$($_.Value)" }
  if ($draft) { $line += '   [' + ($draft -join ', ') + ']' }
  Write-Host $line -ForegroundColor Yellow
}
$vram = (nvidia-smi --query-gpu=memory.used --format=csv,noheader,nounits)
Write-Host ('VRAM used: {0:N1} GB   Free RAM: {1:N1} GB' -f ($vram/1024), ((Get-CimInstance Win32_OperatingSystem).FreePhysicalMemory/1MB))

# 2) Web search with tools
$body = @{
  model         = $model
  system_prompt = @'
You can search the web with web_search and read pages with read_page.
- Start with one web_search. If the snippets answer the question, answer and stop.
- To read a page, call read_page with a short `question` describing what you need.
- Prefer primary sources. Stop once two independent sources agree or one authoritative source answers.
- If a page fails (403, empty), use another result. Never repeat the same search.
- Budget for a simple fact: 1 search, 0-1 page reads. When a result says the limit is reached, answer immediately.
Answer briefly, then cite the URLs you used.
'@
  input         = "What open-weight model did Alibaba's Qwen team release in December 2026? Give the name, release date and license."
  integrations  = @('mcp/searxng')
} | ConvertTo-Json

$sw.Restart()
try {
  $r = Invoke-RestMethod http://localhost:1234/api/v1/chat -Method Post -ContentType 'application/json' -Headers $h -Body $body -TimeoutSec 280
  Write-Host ('OK in {0:N1}s' -f $sw.Elapsed.TotalSeconds) -ForegroundColor Green
  if ($r.stats) { Write-Host ('Tokens: input {0}, output {1}, reasoning {2}' -f $r.stats.input_tokens, $r.stats.total_output_tokens, $r.stats.reasoning_output_tokens) -ForegroundColor Yellow }
  foreach ($o in $r.output) {
    switch ($o.type) {
      'tool_call' { Write-Host ('TOOL CALL: {0}  {1}' -f $o.tool, ($o.arguments | ConvertTo-Json -Compress -Depth 5)) -ForegroundColor Cyan }
      'message'   { Write-Host "`nANSWER:`n$($o.content)" }
      'reasoning' { }
      default     { Write-Host "[$($o.type)]" }
    }
  }
} catch {
  $m = if ($_.ErrorDetails.Message) { $_.ErrorDetails.Message } else { $_.Exception.Message }
  Write-Host ('FAILED: ' + $m) -ForegroundColor Red
}
