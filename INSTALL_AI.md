# Cláudio, o Editor (v2) — Guia de Instalação e Migração para Agentes de IA

> **Público deste documento:** agentes autônomos de código (Claude Code, Antigravity `agy`, Codex, Cursor, etc.) executando a instalação limpa do **Cláudio v2** ou a migração **v1 → v2** na máquina do usuário.
> **Para humanos:** veja [`README.md`](./README.md).

---

## 0. Regras obrigatórias de segurança para o agente

1. **Nunca remova a WSL (`wsl --unregister`) nem apague pastas do usuário sem antes:**
   - fazer backup de `~/.config/claudio/` (e, no Windows com WSL, de `\\wsl$\<distro>\home\<user>\.config\claudio\`),
   - concluir TODA a instalação da v2 no Windows nativo **e validar indexando 1 clipe real com transcrição na GPU/CPU** (somente depois disso oferecer a remoção da WSL!),
   - verificar se existem outros projetos/arquivos importantes dentro da WSL, e
   - obter **confirmação explícita** do usuário antes de executar `wsl --unregister`.
2. **Nunca grave segredos, tokens ou chaves de API** no repositório Git nem no vault Obsidian. Chaves opcionais ficam apenas em `~/.config/claudio/keys.json` (permissão `0600`).
3. **Não instale o `@google/gemini-cli`** (descontinuado pelo Google para contas pessoais). Para provedor Gemini sem API key, use **Antigravity CLI (`agy`)**.
4. **Não instale `premiere-pro-mcp` nem extensão CEP.** A v2 usa exclusivamente o plugin UXP nativo (`uxp-premiere/`, `com.bernardotraad.claudio.v2`) e o daemon único na porta `127.0.0.1:7788`.
5. **No Windows, instale 100% nativamente** (PowerShell + Python/uv + CUDA nativo). **Não** use WSL para o Cláudio v2.

---

## 1. Fase de Diagnóstico (execute primeiro, sem modificar nada)

Colete o estado atual do ambiente para decidir automaticamente entre **Caminho A (Instalação limpa)** e **Caminho B (Upgrade v1 → v2)**.

### macOS
```bash
uname -a
which python3 uv ffmpeg ffprobe node npm claude agy codex ollama || true
lsof -nP -iTCP:7788 -sTCP:LISTEN || true
ls -la ~/.config/claudio 2>/dev/null || true
ls -la ~/Library/Application\ Support/Adobe/CEP/extensions/ 2>/dev/null || true
npm list -g --depth=0 2>/dev/null | grep -E "premiere-pro-mcp|gemini-cli|claude-code|codex" || true
uv tool list 2>/dev/null | grep -i claudio || true
```

### Windows (PowerShell nativo)
```powershell
$PSVersionTable.PSVersion
foreach ($cmd in "python","uv","ffmpeg","ffprobe","node","npm","claude","agy","codex","ollama","nvidia-smi","wsl") {
  $p = Get-Command $cmd -ErrorAction SilentlyContinue
  "$cmd => $($p.Source)"
}
Get-NetTCPConnection -LocalPort 7788 -State Listen -ErrorAction SilentlyContinue
Test-Path "$HOME\.config\claudio"
Get-ChildItem "$env:APPDATA\Adobe\CEP\extensions" -ErrorAction SilentlyContinue
wsl --list --verbose 2>$null
```

### Árvore de decisão
- Se detectar **qualquer** artefato da v1 (`com.claudio.panel`, `premiere-pro-mcp`, `uv tool claudio` 0.x, ou `claudio` instalado dentro da WSL no Windows) → execute **Seção 2 (Migração v1 → v2)** e depois **Seção 3 (Instalação v2)**.
- Caso contrário → vá direto para **Seção 3 (Instalação v2)**.
- Pergunte ao usuário apenas o que não puder ser inferido:
  1. Pasta desejada para o repositório (padrão: `~/claudio` no Mac ou `$HOME\claudio` no Windows).
  2. Se quer instalação **completa** (`--extra all`, + `--extra cuda` se houver `nvidia-smi` no Windows) ou **mínima** (sem STT/visão/Playwright locais).
  3. (Somente no Caminho B no Windows com WSL): confirmar explicitamente se deseja remover a distro WSL após o backup.

---

## 2. Caminho B — Migração e limpeza da v1 (pule se for instalação limpa)

> Peça ao usuário para **fechar o Adobe Premiere Pro e o Claude Desktop** antes de prosseguir.

### 2.1 Backup e preservação de dados (OBRIGATÓRIO)

- **macOS:** `~/.config/claudio/` já está no caminho nativo; apenas confirme que existe e não apague.
- **Windows (migração de WSL Ubuntu → Windows nativo):**
  ```powershell
  $wslUser = (wsl -d Ubuntu -- whoami).Trim()
  $src = "\\wsl$\Ubuntu\home\$wslUser\.config\claudio"
  $dst = "$HOME\.config\claudio"
  if (Test-Path $src) {
    New-Item -ItemType Directory -Force -Path $dst | Out-Null
    Copy-Item -Path "$src\*" -Destination $dst -Recurse -Force
  }
  ```
  Em seguida, inspecione `"$HOME\.config\claudio\perfil.json"` e `"$HOME\.config\claudio\settings.json"`:
  - Converta qualquer caminho `/mnt/<letra>/...` para `<LETRA>:\...` (ex.: `/mnt/e/Fotos` → `E:\Fotos`).
  - Converta `/home/<user>/...` que aponte para arquivos copiados para o Windows para o novo caminho nativo.
  - Remova eventual chave obsoleta que force backend/caminho da WSL.

### 2.2 Remoção do que não é mais necessário

#### macOS
```bash
# 1. Encerra qualquer processo antigo na porta 7788 (ex.: premiere_bridge.js do premiere-pro-mcp)
PIDS=$(lsof -tiTCP:7788 -sTCP:LISTEN 2>/dev/null || true)
[ -n "$PIDS" ] && kill $PIDS || true

# 2. Remove pacotes npm/CLI obsoletos
npm uninstall -g premiere-pro-mcp 2>/dev/null || true
npm uninstall -g @google/gemini-cli 2>/dev/null || true

# 3. Remove MCPs antigos do Claude Code
claude mcp remove -s user premiere-pro 2>/dev/null || true
claude mcp remove -s user claudio 2>/dev/null || true

# 4. Remove extensões CEP antigas
rm -rf "$HOME/Library/Application Support/Adobe/CEP/extensions/com.claudio.panel"
rm -rf "$HOME/Library/Application Support/Adobe/CEP/extensions/com.premiere.mcp"*

# 5. Remove claudio v1 via uv tool (se instalado globalmente)
uv tool uninstall claudio 2>/dev/null || true
```
Verifique também estes arquivos JSON (se existirem) e remova entradas `premiere-pro` / `claudio` antigas:
- `~/.claude.json`
- `~/Library/Application Support/Claude/claude_desktop_config.json`
- Plugins UXP antigos no Creative Cloud: instrua o usuário a desinstalar `premiere-pro-mcp` em **Creative Cloud › Plugins › Gerenciar plugins** se aparecer lá.

#### Windows (PowerShell nativo)
```powershell
# 1. Encerra qualquer processo na porta 7788
Get-NetTCPConnection -LocalPort 7788 -State Listen -ErrorAction SilentlyContinue |
  ForEach-Object { Stop-Process -Id $_.OwningProcess -Force -ErrorAction SilentlyContinue }

# 2. Remove pacotes npm e MCPs obsoletos
npm uninstall -g premiere-pro-mcp 2>$null
npm uninstall -g @google/gemini-cli 2>$null
claude mcp remove -s user premiere-pro 2>$null
claude mcp remove -s user claudio 2>$null

# 3. Remove extensões CEP antigas
Remove-Item -Recurse -Force "$env:APPDATA\Adobe\CEP\extensions\com.claudio.panel" -ErrorAction SilentlyContinue
Remove-Item -Recurse -Force "$env:APPDATA\Adobe\CEP\extensions\com.premiere.mcp*" -ErrorAction SilentlyContinue
```
Verifique também e limpe entradas `premiere-pro` / `claudio` que chamem `wsl.exe -d Ubuntu`:
- `%USERPROFILE%\.claude.json`
- `%LOCALAPPDATA%\Packages\Claude_pzs8sxrjxfjjc\LocalCache\Roaming\Claude\claude_desktop_config.json` (Claude Desktop MSIX)

### 2.3 Remoção segura da WSL no Windows (**EXECUTAR APENAS APÓS A SEÇÃO 4!**)

> **REGRA CRÍTICA:** **NÃO** remova a WSL antes de terminar a **Seção 3 (Instalação da v2)** e validar a **Seção 4 (incluindo indexar 1 clipe real no Windows nativo com transcrição salva)**! Só volte aqui depois que o Windows nativo estiver 100% comprovado funcionando.

1. Liste o que existe dentro da home do usuário na WSL (`wsl -d Ubuntu -- ls -la ~`) e informe o usuário se houver qualquer pasta além do Cláudio (ex.: `.ssh`, outros repositórios).
2. Se o usuário usava **RIFE** ou **vozes locais** (Kokoro/Chatterbox), lembre de reinstalar `~/.local/opt/claudio-gpu` / `claudio-clone` / `Practical-RIFE` fora da WSL antes.
3. **Aguarde confirmação explícita do usuário.**
4. Somente após confirmado:
   ```powershell
   wsl --shutdown
   wsl --unregister Ubuntu
   ```
   *(Opcional, se o usuário pedir para desativar o recurso do Windows por completo, em PowerShell elevado: `dism.exe /online /disable-feature /featurename:Microsoft-Windows-Subsystem-Linux /norestart`.)*

---

## 3. Instalação da v2 (Caminho A e continuação do Caminho B)

### 3.1 Garantir pré-requisitos do sistema

#### macOS
Instale apenas o que faltou na Fase 1:
```bash
brew install ffmpeg node uv
```

#### Windows (PowerShell nativo)
Instale apenas o que faltou na Fase 1:
```powershell
winget install --id Gyan.FFmpeg -e --accept-source-agreements --accept-package-agreements
winget install --id OpenJS.NodeJS.LTS -e --accept-source-agreements --accept-package-agreements
winget install --id astral-sh.uv -e --accept-source-agreements --accept-package-agreements
```
> Atualize o `PATH` na sessão atual se algum binário recém-instalado não aparecer imediatamente.

### 3.2 Clonar ou atualizar o repositório

```bash
# macOS (ajuste o diretório se o usuário preferir outro)
REPO_DIR="$HOME/claudio"
if [ -d "$REPO_DIR/.git" ]; then
  git -C "$REPO_DIR" fetch origin && git -C "$REPO_DIR" checkout main && git -C "$REPO_DIR" pull --ff-only
else
  git clone https://github.com/bernardotraad/claudio.git "$REPO_DIR"
fi
```

```powershell
# Windows (PowerShell)
$REPO_DIR = "$HOME\claudio"
if (Test-Path "$REPO_DIR\.git") {
  git -C $REPO_DIR fetch origin; git -C $REPO_DIR checkout main; git -C $REPO_DIR pull --ff-only
} else {
  git clone https://github.com/bernardotraad/claudio.git $REPO_DIR
}
```

### 3.3 Instalar ambiente Python (`uv sync`)

- **macOS (Apple Silicon / Intel):**
  ```bash
  uv --directory "$REPO_DIR" sync --extra all --extra dev
  uv --directory "$REPO_DIR" run playwright install --only-shell chromium
  ```
- **Windows com GPU NVIDIA (`nvidia-smi` presente):**
  ```powershell
  uv --directory $REPO_DIR sync --extra all --extra cuda --extra dev
  uv --directory $REPO_DIR run playwright install --only-shell chromium
  ```
- **Windows sem GPU NVIDIA:**
  ```powershell
  uv --directory $REPO_DIR sync --extra all --extra dev
  uv --directory $REPO_DIR run playwright install --only-shell chromium
  ```

> Repita o `playwright install` **a cada atualização**: cada versão do Playwright exige o seu próprio navegador. Confirme com `claudio doctor` (`overlay_browser.ready: true` e `browser: "playwright"`). Se o passo for pulado, o Cláudio baixa o navegador no primeiro overlay e, sem internet, usa Chrome/Edge.

> Se o usuário pedir instalação mínima (sem STT/CLIP/overlays locais), troque `--extra all` por apenas `uv --directory ... sync --extra dev`.

### 3.4 Compilar e empacotar o plugin UXP (`claudio-v2.ccx`)

```bash
# macOS
npm --prefix "$REPO_DIR/uxp-premiere" install
npm --prefix "$REPO_DIR/uxp-premiere" run build
uv --directory "$REPO_DIR" run claudio install-uxp --out "$REPO_DIR/claudio-v2.ccx"
```

```powershell
# Windows (PowerShell)
npm --prefix "$REPO_DIR\uxp-premiere" install
npm --prefix "$REPO_DIR\uxp-premiere" run build
uv --directory $REPO_DIR run claudio install-uxp --out "$REPO_DIR\claudio-v2.ccx"
```

**Validação do `.ccx`:** verifique que o arquivo foi criado com `ZIP_STORED` e raiz `com.bernardotraad.claudio.v2/manifest.json` (`install-uxp` já garante isso).
**Ação do usuário (UI do Creative Cloud):** peça ao usuário para dar **duplo clique em `claudio-v2.ccx`** (ou abra o arquivo com `open "$REPO_DIR/claudio-v2.ccx"` no Mac / `Invoke-Item "$REPO_DIR\claudio-v2.ccx"` no Windows, se autorizado) para concluir a instalação pelo Unified Plugin Installer Agent do Creative Cloud.

### 3.5 Registrar o MCP enxuto (16 tools) nos clientes presentes

Use sempre o **caminho absoluto** do executável dentro da `.venv` (no macOS o Premiere/Claude aberto pelo Dock não herda o `PATH` do terminal):

- **macOS:** `$MCP_BIN="$REPO_DIR/.venv/bin/claudio-mcp"`
- **Windows:** `$MCP_BIN="$REPO_DIR\.venv\Scripts\claudio-mcp.exe"`

Registre em cada cliente detectado na Fase 1:
- **Claude Code:**
  ```bash
  claude mcp add -s user claudio -- "$MCP_BIN"
  ```
- **Antigravity CLI (`agy`):**
  ```bash
  agy mcp add claudio -- "$MCP_BIN"
  ```
- **Claude Desktop (opcional, se instalado):** adicione em `mcpServers` no `claude_desktop_config.json`:
  ```json
  {
    "mcpServers": {
      "claudio": {
        "command": "<CAMINHO_ABSOLUTO_DO_CLAUDIO_MCP>",
        "args": []
      }
    }
  }
  ```

### 3.6 Configurar autostart do daemon (`127.0.0.1:7788`)

- **macOS (LaunchAgent):**
  ```bash
  uv --directory "$REPO_DIR" run claudio autostart
  launchctl unload "$HOME/Library/LaunchAgents/com.bernardotraad.claudio.daemon.plist" 2>/dev/null || true
  launchctl load -w "$HOME/Library/LaunchAgents/com.bernardotraad.claudio.daemon.plist"
  ```
- **Windows (Task Scheduler com `pythonw.exe` — sem janela de console):**
  ```powershell
  uv --directory $REPO_DIR run claudio autostart
  schtasks /Run /TN ClaudioV2Daemon
  ```

### 3.7 Configurar Ollama / RTX 3060 (opcional, se o usuário usar GPU local)

- Se Ollama estiver na própria máquina: `ollama pull gemma4:12b`.
- Se Ollama estiver em outra máquina via Tailscale/LAN, grave `ollama_url` e `ollama_model` em `~/.config/claudio/settings.json` (sem gravar senhas no repositório).

---

## 4. Verificação obrigatória ("Definition of Done")

Antes de informar ao usuário que a instalação/migração terminou, execute **todos** estes checks e reporte o resultado:

1. **Testes automatizados verdes:**
   ```bash
   uv --directory "$REPO_DIR" run pytest -q
   npm --prefix "$REPO_DIR/uxp-premiere" test
   ```
   Esperado: todos os testes Python e UXP passando (`0` falhas).
2. **`claudio doctor` saudável:**
   ```bash
   uv --directory "$REPO_DIR" run claudio doctor
   ```
   Esperado: exit code `0`, `ffmpeg` e `ffprobe` resolvidos, versão `2.1.x`+.
3. **Daemon ativo e autenticado na porta `7788` (e NÃO o `node` antigo da v1):**
   ```bash
   curl -sS http://127.0.0.1:7788/health
   curl -sS -H "X-Claudio-Token: $(cat ~/.config/claudio/daemon.token)" http://127.0.0.1:7788/api/providers
   ```
   Esperado: `/health` HTTP `200` (`ok: true`) e `/api/providers` HTTP `200` com `claude`, `gemini`, `openai`, `ollama` (e `401` se chamado sem o token).
4. **No Windows nativo (antes de qualquer remoção da WSL):** indexar 1 clipe real com áudio (`media_index(action="clip", path=...)`) e confirmar `n_words > 0` + `stt_engine` (`whisper-cuda` ou fallback `whisper-cpu`).
5. **Plugin UXP instalado:** confirmar com o usuário que abriu o Premiere Pro (**Janela › Plugins › Cláudio v2**), que a bolinha de conexão ficou **verde** e que o provedor desejado aparece pronto na aba **Provedores**. *(Nota: o `claudio install-uxp` embute automaticamente o `daemon.token` local no `.ccx`; se o token mudar no futuro, basta rodar `claudio install-uxp` e reinstalar o `.ccx`.)*

---

## 5. Armadilhas conhecidas (evite estes erros!)

| Sintoma | Causa raiz | Solução |
|---|---|---|
| `Errno 48: Address already in use` na porta `7788` | `premiere_bridge.js` do antigo `premiere-pro-mcp` ainda rodando | Mate o processo `node` na porta `7788`, desinstale `premiere-pro-mcp` e remova `premiere-pro` do `~/.claude.json` / Claude Desktop / Antigravity |
| Erro ao abrir `.ccx` no Creative Cloud | Zip criado manualmente com deflate ou sem pasta raiz `<pluginId>/` | Use sempre `uv run claudio install-uxp --out ./claudio-v2.ccx` (`ZIP_STORED` + `<pluginId>/`) |
| `gemini-cli` falha no login Google | `@google/gemini-cli` foi descontinuado para contas pessoais | Desinstale `@google/gemini-cli` e instale `agy` (Antigravity CLI) |
| Janela preta de terminal abre no login do Windows | Tarefa agendada apontando para `claudio-daemon.exe` em vez de `pythonw.exe` | Use `uv run claudio autostart` (já usa `pythonw.exe -m claudio.daemon.app` automaticamente) |
| MCP falha quando chamado pelo Premiere/Claude no Mac | `PATH` mínimo do Dock sem `/opt/homebrew/bin` | Use caminho absoluto do `claudio-mcp` no registro MCP e mantenha `LaunchAgent` gerado por `claudio autostart` |
| Perfil de cliente ainda manda aplicar `-90°` em verticais | Nota antiga da época do FCP7 XML | No modo nativo UXP da v2, verticais entram com `rotation_deg = 0` (+ escala `50%` se 4K→1080p) e horizontais em `9:16` levam `rotation_deg = 90` + escala |
