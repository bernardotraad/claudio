# Cláudio, o Editor (v2)

> **Quer que uma IA instale ou migre tudo para você?**
> Abra o Claude Code, Antigravity (`agy`) ou Codex e mande:
> *"Leia o arquivo [`INSTALL_AI.md`](./INSTALL_AI.md) deste repositório e execute a instalação (ou migração da v1 para a v2) passo a passo nesta máquina."*

O **Cláudio** é um assistente de edição de vídeo para **Adobe Premiere Pro 25.6+ / 2027** que **enxerga e ouve o material bruto**, decupa takes, monta sequências direto na sua timeline (sem precisar importar XML nem duplicar clipes), gera legendas e overlays com canal alpha, sincroniza multicâmera e faz controle de qualidade (QC) de áudio, cor e ritmo.

Na **v2**, o Cláudio foi reconstruído do zero para rodar **nativamente no macOS e no Windows (sem WSL)**, com **um único plugin UXP** e **um único daemon local**.

---

## O que o Cláudio v2 faz

- **Mini entrevista antes de montar:** o Cláudio olha o material e pergunta só o que falta: 4K ou 1080p, 16:9 ou 9:16, com ou sem legenda, e se alguma câmera filmada de lado precisa ser virada. As respostas ficam salvas por edição.
- **Sem XML do começo ao fim:** estéreo, limpeza de fala, SFX, multicam, corte automático, câmera lenta e desaninhar trabalham na sequência aberta. O que o Premiere não deixa o plugin refazer (velocidade, crossfade de áudio, Lumetri, MOGRT) é listado na resposta.
- **Montagem nativa direto no Premiere (zero XML, zero clipe duplicado):** reaproveita os clipes que já estão nos seus bins, aplica In/Out exatos, escala/rotação corretas (verticais de câmera em `0°` + escala; horizontais em `9:16` com `90°` + escala), J/L-cuts de áudio sem cortar a V1, alternativas desativadas em trilha superior e marcadores — tudo com `Cmd+Z` / `Ctrl+Z` atômico.
- **Painel nativo no Premiere (`Cláudio v2`, UXP Manifest v5):** substitui a extensão CEP antiga e o `premiere-pro-mcp`. Funciona em 3 abas (**Chat**, **Fluxo** com ações locais que não gastam crédito de IA, e **Buscar** por fala/notas/imagem clicando para abrir no Source Monitor) + aba **Provedores**.
- **Escolha seu provedor de IA (sem chave de API extra):** use suas contas já logadas via CLI — **Claude Code** (`/login`), **Gemini 4 via Antigravity CLI (`agy`)**, **ChatGPT/Codex CLI** ou **Ollama local** (ex.: `gemma4:12b` numa RTX 3060, inclusive com Wake-on-LAN via Home Assistant). Chaves de API continuam suportadas como fallback opcional.
- **Decupagem visual de verdade + DSP local:**
  - Transcrição local com autodetecção de idioma (`mlx-whisper` no Apple Silicon, `faster-whisper` CUDA com pré-carga automática de DLLs e fallback seguro para CPU no Windows, além de NVDEC com fallback CPU), separação de takes repetidos, *snap cut*, geração de *selects* com marcadores, sidecars legíveis (`<clipe>.md` + `_CLAUDIO.md`) e detecção de câmera/Log (`S-Log3`, `C-Log3`, etc.).
  - Decupagem visual em tira **2×2 (4 quadros)** com VLM local (`gemma4:12b` na GPU) avaliando foco, estabilidade (*jerk*), enquadramento e ação para descartar takes tremidos ou desfocados antes do corte.
  - Sincronização **multicâmera** estilo PluralEyes (GCC-PHAT + correção de drift), mapa musical (BPM, downbeats, drop, plano de trilha com ducking automático), alinhamento de SFX pelo ataque/clímax e limpeza de estéreo/dual-mono.
- **Segurança local por padrão:** o daemon em `127.0.0.1:7788` bloqueia origens web externas (`Origin` check em HTTP e WebSockets) e exige token compartilhado gerado automaticamente em `~/.config/claudio/daemon.token` (`0600`) — embutido automaticamente no seu `.ccx` local pelo `claudio install-uxp`.
- **QC técnico antes de exportar (`premiere_qc`):** checagem de buracos na timeline, loudness EBU R128 (LUFS + True Peak), fold-down para mono (celular), tags de cor Rec.709, ritmo visual e *flash frames*.
- **Overlays, tipografia cinética e legendas:** `.srt` limpo, legendas/overlays RGBA (`PNG-in-MOV` ou `ProRes 4444`) via Playwright, presets cinéticos e compatibilidade com a skill `motion-designer`.
- **MCP enxuto (16 ferramentas):** ~15× menor no contexto do LLM do que a v1 (~4k tokens vs ~120k), mantendo índice SQLite (`_claudio/job.db` com FTS5 e fingerprint `xxHash64` para mover o projeto entre Windows e Mac sem perder o índice).

---

## Como o sistema funciona (visão geral)

```text
Premiere Pro 25.6+ / 2027
   └── Painel UXP "Cláudio v2" (com.bernardotraad.claudio.v2)
         ↕ WebSocket (127.0.0.1:7788)
   Daemon local único (`claudio daemon`, ~77 MB RAM ocioso)
         ├── Ações locais sem IA (indexar, decupar 3060, buscar, QC, estéreo, SRT)
         └── Chat multi-provedor (Claude / Antigravity agy / Codex / Ollama)
               ↕ MCP stdio enxuto (`claudio-mcp`, 16 tools)
```

---

# Guia de Instalação (2 Partes)

Escolha o cenário que corresponde à sua máquina:
- **[Parte 1 — Instalação limpa (direto para a v2)](#parte-1--instalação-limpa-direto-para-a-v2)**: máquina nova ou sem o Cláudio v1 instalado.
- **[Parte 2 — Upgrade da v1 para a v2 (+ limpeza)](#parte-2--upgrade-da-v1-para-a-v2--limpeza)**: você já usava o Cláudio v1 (CEP, `premiere-pro-mcp`, WSL/Ubuntu no Windows) e quer migrar reaproveitando suas configurações e removendo o que não é mais necessário.

---

## Parte 1 — Instalação limpa (direto para a v2)

### Pré-requisitos
- **Premiere Pro 25.6+** (ou 2026/2027) com suporte a plugins UXP.
- **Python 3.11+** e **[`uv`](https://docs.astral.sh/uv/)** (gerenciador de pacotes Python).
- **`ffmpeg` e `ffprobe`** no `PATH`.
- **Node.js 20+** (necessário para compilar o plugin UXP a partir do código-fonte e, opcionalmente, para CLIs npm).
- **Ao menos um provedor de IA** (escolha um ou mais):
  - **Claude Code:** `claude` autenticado (`claude` → `/login`)
  - **Gemini (via Antigravity CLI):** `agy` autenticado com sua conta Google *(substitui o antigo `@google/gemini-cli`)*
  - **ChatGPT / OpenAI:** `codex` autenticado (`codex login`)
  - **Ollama local (GPU):** `ollama` com `gemma4:12b` (ou via rede/Tailscale)

---

### Passo 1 — Instalar dependências do sistema

#### macOS (Apple Silicon / Intel)
```bash
# Homebrew (se ainda não tiver) + ffmpeg, node e uv
brew install ffmpeg node uv
```

#### Windows 10/11 (nativo — **NÃO precisa de WSL!**)
Abra o **PowerShell** (normal, não precisa de Ubuntu/WSL):
```powershell
winget install --id Gyan.FFmpeg -e
winget install --id OpenJS.NodeJS.LTS -e
winget install --id astral-sh.uv -e
```
> Feche e reabra o PowerShell após o `winget` para que `ffmpeg`, `node` e `uv` entrem no `PATH`.

---

### Passo 2 — Clonar o repositório e instalar o Cláudio v2

#### macOS
```bash
git clone https://github.com/bernardotraad/claudio.git ~/claudio
cd ~/claudio

# Instalação completa (transcrição local mlx-whisper + busca visual CLIP + overlays Playwright)
uv sync --extra all --extra dev

# Navegador leve dos overlays e legendas RGBA (se pular, ele é baixado no primeiro overlay)
uv run playwright install --only-shell chromium
```

#### Windows (PowerShell nativo)
```powershell
git clone https://github.com/bernardotraad/claudio.git "$HOME\claudio"
cd "$HOME\claudio"

# Com GPU NVIDIA (ex.: RTX 3060) — inclui CUDA para faster-whisper:
uv sync --extra all --extra cuda --extra dev

# Sem GPU NVIDIA (somente CPU):
# uv sync --extra all --extra dev

# Navegador leve dos overlays (se pular, ele é baixado no primeiro overlay)
uv run playwright install --only-shell chromium
```

> **Atualizando depois?** Rode de novo o mesmo `uv sync` e o `playwright install` acima: cada versão do Playwright usa o seu próprio navegador. Se esquecer, o Cláudio baixa o certo no primeiro overlay; sem internet, usa o Chrome ou o Edge instalado. `uv run claudio doctor` mostra a situação em `overlay_browser`.

> **Instalação enxuta (opcional):** se você só quer o núcleo + Premiere sem transcrição/visão/overlays locais, basta `uv sync`.

---

### Passo 3 — Compilar e instalar o plugin UXP no Premiere Pro

#### macOS
```bash
cd ~/claudio
npm --prefix uxp-premiere install
npm --prefix uxp-premiere run build
uv run claudio install-uxp --out ./claudio-v2.ccx
```
Dê **dois cliques em `claudio-v2.ccx`** — o Creative Cloud instala o plugin automaticamente.

#### Windows (PowerShell)
```powershell
cd "$HOME\claudio"
npm --prefix uxp-premiere install
npm --prefix uxp-premiere run build
uv run claudio install-uxp --out .\claudio-v2.ccx
```
Dê **dois cliques em `claudio-v2.ccx`** para instalar pelo Creative Cloud (ou carregue `uxp-premiere\dist\manifest.json` no **Adobe UXP Developer Tool**).

No Premiere Pro, abra o painel em:
**Janela › Plugins › Cláudio v2** (ou **Window › Plugins › Cláudio v2**).

---

### Passo 4 — Configurar provedores de IA e registrar o MCP

Instale e faça login em um ou mais provedores (nenhum exige chave de API se usar a CLI):

- **Claude Code:** `npm i -g @anthropic-ai/claude-code` → rode `claude` e faça `/login`.
  Registre o MCP enxuto (16 tools):
  ```bash
  # macOS
  claude mcp add -s user claudio -- "$HOME/claudio/.venv/bin/claudio-mcp"
  ```
  ```powershell
  # Windows (PowerShell)
  claude mcp add -s user claudio -- "$HOME\claudio\.venv\Scripts\claudio-mcp.exe"
  ```
- **Antigravity CLI (`agy`, para Gemini 4):** instale o `agy`, faça login com sua conta Google e registre o MCP:
  ```bash
  # macOS
  agy mcp add claudio -- "$HOME/claudio/.venv/bin/claudio-mcp"
  ```
  ```powershell
  # Windows (PowerShell)
  agy mcp add claudio -- "$HOME\claudio\.venv\Scripts\claudio-mcp.exe"
  ```
- **Codex CLI (ChatGPT):** `npm i -g @openai/codex` → `codex login`.
- **Ollama local (opcional, para decupagem visual gratuita na GPU):**
  ```bash
  ollama pull gemma4:12b
  ```
  Se o Ollama rodar em outra máquina (ex.: desktop com RTX 3060 via Tailscale), configure em `~/.config/claudio/settings.json`:
  ```json
  {
    "ollama_url": "http://100.x.y.z:11434",
    "ollama_model": "gemma4:12b"
  }
  ```

---

### Passo 5 — Ativar inicialização automática do daemon e verificar tudo

O daemon local (`127.0.0.1:7788`) consome ~77 MB de RAM parado e precisa estar rodando enquanto você usa o Premiere.

#### macOS (LaunchAgent)
```bash
cd ~/claudio
uv run claudio autostart
launchctl load -w ~/Library/LaunchAgents/com.bernardotraad.claudio.daemon.plist
```

#### Windows (Agendador de Tarefas silencioso com `pythonw.exe`, sem janela de terminal)
```powershell
cd "$HOME\claudio"
uv run claudio autostart
# Para iniciar imediatamente nesta sessão sem reiniciar o PC:
schtasks /Run /TN ClaudioV2Daemon
```

#### Conferência final (macOS e Windows)
```bash
uv run claudio doctor
```
Verifique se `ffmpeg`, `ffprobe` e ao menos uma CLI (`claude_cli` / `agy_cli` / `codex_cli`) ou `ollama_configured` aparecem preenchidos. Abra o Premiere Pro e confira se a bolinha do painel **Cláudio v2** ficou **verde** com o nome do projeto/sequência.

---

## Parte 2 — Upgrade da v1 para a v2 (+ limpeza)

Se você já usava o **Cláudio v1**, **não precisa começar do zero**: suas preferências, perfis de cliente e índices de projetos podem ser reaproveitados, e dá para remover tudo o que a v1 exigia e a v2 eliminou.

### O que você REAPROVEITA (não apague!)
| Item | Onde fica | Observação |
|---|---|---|
| Configurações e perfil do editor | `~/.config/claudio/` (`perfil.json`, `settings.json`, `keys.json`) | No Windows v1, estava dentro da WSL em `\\wsl$\Ubuntu\home\<user>\.config\claudio\` — copie para `C:\Users\<user>\.config\claudio\` **antes** de remover a WSL! |
| Perfis de cliente (Vault Obsidian) | Pasta `trabalho/clientes/` no seu vault | 100% compatível com a v2. |
| Projetos já indexados (`_claudio/`) | Pasta `_claudio/` dentro de cada job | A v2 lê projetos existentes e migra/enriquece automaticamente no `job.db`. |

### O que NÃO É MAIS NECESSÁRIO na v2 (pode remover!)
- **Extensão CEP antiga do Cláudio (`com.claudio.panel`)** — substituída pelo plugin UXP `claudio-v2.ccx`.
- **`premiere-pro-mcp`** (pacote npm global + extensão CEP/UXP dele + `premiere_bridge.js` que disputa a porta `7788`!) — a v2 fala direto com o Premiere via UXP nativo.
- **Entrada `premiere-pro`** no `~/.claude.json`, no Claude Desktop e no Antigravity — removê-la evita conflito na porta `7788` e economiza centenas de milhares de tokens.
- **WSL / Ubuntu no Windows** *(caso você só tenha instalado a WSL por causa do Cláudio v1)* — a v2 roda **100% nativa no Windows** com `faster-whisper` + CUDA direto na sua GPU NVIDIA.
- **`@google/gemini-cli`** (descontinuado pelo Google para contas pessoais) — substituído pelo **Antigravity CLI (`agy`)**.
- **Instalação antiga `uv tool` / editable do `claudio` v1** (`claudio-run`, `claudio-panel`, `claudio-doctor`).

---

### Migração no macOS (v1 → v2)

1. **Feche o Premiere Pro e o Claude Desktop.**
2. **Remova a extensão CEP antiga e o `premiere-pro-mcp`:**
   ```bash
   # Remove o MCP antigo do Premiere (que ocupava a porta 7788)
   npm uninstall -g premiere-pro-mcp || true
   claude mcp remove -s user premiere-pro || true
   claude mcp remove -s user claudio || true

   # Remove extensões CEP antigas do Cláudio e do premiere-pro-mcp (se existirem)
   rm -rf ~/Library/Application\ Support/Adobe/CEP/extensions/com.claudio.panel
   rm -rf ~/Library/Application\ Support/Adobe/CEP/extensions/com.premiere.mcp*
   rm -rf /Library/Application\ Support/Adobe/CEP/extensions/com.claudio.panel 2>/dev/null || true

   # Remove o pacote antigo claudio v1 instalado via uv tool (se existir)
   uv tool uninstall claudio || true

   # Remove o @google/gemini-cli descontinuado (se existir)
   npm uninstall -g @google/gemini-cli || true
   ```
   > Se você também instalou o plugin UXP do `premiere-pro-mcp` pelo Creative Cloud, desinstale-o em **Creative Cloud › Plugins › Gerenciar plugins**.
   > Se usa **Claude Desktop**, abra `~/Library/Application Support/Claude/claude_desktop_config.json` e remova as entradas `premiere-pro` e `claudio` antigas (substituindo `claudio` pelo novo `claudio-mcp`, se desejar usar no Desktop).
3. **Instale a v2** seguindo a **[Parte 1 (Passos 2 a 5)](#passo-2--clonar-o-repositório-e-instalar-o-cláudio-v2)**.
   - Suas configurações em `~/.config/claudio/` já são lidas automaticamente.
   - Confirme que nada antigo ocupa a porta `7788`: `lsof -nP -iTCP:7788 -sTCP:LISTEN` (deve aparecer apenas o `python` do `claudio daemon`).

---

### Migração no Windows (v1 com WSL → v2 nativo sem WSL)

1. **Feche o Premiere Pro e o Claude Desktop.**
2. **ANTES DE MEXER NA WSL — faça backup da sua pasta `~/.config/claudio` para o Windows nativo:**
   Abra o **PowerShell**:
   ```powershell
   # Descobre o nome da distro e do usuário dentro da WSL
   $wslUser = (wsl -d Ubuntu -- whoami).Trim()
   $src = "\\wsl$\Ubuntu\home\$wslUser\.config\claudio"
   $dst = "$HOME\.config\claudio"

   if (Test-Path $src) {
     New-Item -ItemType Directory -Force -Path $dst | Out-Null
     Copy-Item -Path "$src\*" -Destination $dst -Recurse -Force
     Write-Host "Backup copiado para $dst"
   }
   ```
   > Abra `"$HOME\.config\claudio\perfil.json"` e `"$HOME\.config\claudio\settings.json"` e troque quaisquer caminhos Linux da WSL (`/mnt/d/...`, `/mnt/e/...`) para caminhos Windows nativos (`D:\...`, `E:\...`).
   > Confira também se você tinha **qualquer outro projeto, chave SSH (`~/.ssh`) ou arquivo importante dentro da WSL** antes de removê-la!

3. **Remova o `premiere-pro-mcp`, extensões CEP antigas e entradas MCP antigas:**
   ```powershell
   npm uninstall -g premiere-pro-mcp
   npm uninstall -g @google/gemini-cli
   claude mcp remove -s user premiere-pro
   claude mcp remove -s user claudio

   # Extensões CEP antigas (usuário e sistema)
   Remove-Item -Recurse -Force "$env:APPDATA\Adobe\CEP\extensions\com.claudio.panel" -ErrorAction SilentlyContinue
   Remove-Item -Recurse -Force "$env:APPDATA\Adobe\CEP\extensions\com.premiere.mcp*" -ErrorAction SilentlyContinue
   ```
   - No **Creative Cloud › Plugins › Gerenciar plugins**, desinstale o plugin UXP do `premiere-pro-mcp` (se instalado).
   - No **Claude Desktop** (MSIX: `%LOCALAPPDATA%\Packages\Claude_pzs8sxrjxfjjc\LocalCache\Roaming\Claude\claude_desktop_config.json`), remova as entradas `premiere-pro` e `claudio` que apontavam para `wsl.exe -d Ubuntu -- ...` e aponte `claudio` para `"$HOME\claudio\.venv\Scripts\claudio-mcp.exe"`.

4. **Instale o Cláudio v2 nativo no Windows** seguindo a **[Parte 1 (Passos 1 a 5)](#parte-1--instalação-limpa-direto-para-a-v2)** e **VALIDE ANTES DE APAGAR A WSL:**
   - Com GPU NVIDIA (RTX 3060), use `uv sync --extra all --extra cuda --extra dev`.
   - Ative o daemon silencioso no login com `uv run claudio autostart` (usa `pythonw.exe`, sem abrir janela preta).
   - Teste `uv run claudio doctor` e **indexe pelo menos 1 clipe real** no Windows nativo confirmando que a transcrição foi salva no `job.db` e que a GPU foi usada (ou caiu limpo para CPU).
   - Se você usava **RIFE** (slow-mo) ou **vozes locais** (Kokoro/Chatterbox), reinstale esses extras fora da WSL (`~/.local/opt/claudio-gpu`, `claudio-clone`, `Practical-RIFE`) caso continue usando.

5. **Remova a WSL / Ubuntu (SOMENTE DEPOIS de validar o Passo 4 e se não usar a WSL para mais nada!):**
   > **Atenção:** **NÃO remova a WSL antes de concluir o Passo 4 (teste real no Windows nativo)!** `wsl --unregister Ubuntu` apaga permanentemente todos os arquivos dentro da distro Ubuntu. Só execute depois de confirmar o backup de `~/.config/claudio`, conferir que não há outros projetos lá dentro e validar a indexação nativa no Windows.
   ```powershell
   # 1. Lista suas distros instaladas
   wsl --list --verbose

   # 2. Encerra e remove a distro Ubuntu
   wsl --shutdown
   wsl --unregister Ubuntu
   ```
   *(Opcional, em PowerShell como Administrador, caso queira desativar o recurso do Windows por completo: `dism.exe /online /disable-feature /featurename:Microsoft-Windows-Subsystem-Linux /norestart`.)*

---

## Comandos úteis do dia a dia

| Comando | O que faz |
|---|---|
| `uv run claudio daemon` | Sobe o daemon local (`127.0.0.1:7788`) no terminal atual |
| `uv run claudio autostart` | Configura inicialização automática no login (`--disable` para remover) |
| `uv run claudio install-uxp --out ./claudio-v2.ccx` | Compila e empacota o plugin UXP `.ccx` para o Premiere Pro |
| `uv run claudio doctor` | Checa Python, `ffmpeg`, CLIs de IA, perfil, receitas, Ollama e extras GPU |
| `uv run claudio bench` | Roda benchmark local determinístico (sem gastar crédito de IA) |
| `uv run pytest -q` | Roda a suíte de testes Python |
| `npm --prefix uxp-premiere test` | Roda a suíte de testes da bridge UXP |

---

## Troubleshooting rápido

- **Porta `7788` já em uso (`Address already in use`):** quase sempre é o processo `node` do antigo `premiere-pro-mcp` (`premiere_bridge.js`). Encerre o processo e desinstale `premiere-pro-mcp` + remova a entrada `premiere-pro` do seu cliente MCP.
- **Painel não aparece no Premiere:** confirme Premiere Pro **25.6+** e reinstale o `claudio-v2.ccx` com o Premiere fechado.
- **Gemini deu erro de login (`gemini-cli`):** o `@google/gemini-cli` foi descontinuado pelo Google para contas individuais; use o **Antigravity CLI (`agy`)**, já suportado nativamente pela v2.
- **Clipes verticais virados no Premiere:** a v2 usa montagem nativa UXP (não XML), onde o Premiere já lê a rotação da câmera (`rotation = 0°` para verticais, apenas escala `50%` se 4K em timeline 1080p; `rotation = 90°` + escala para horizontais em timeline vertical `9:16`).

---

## Licença

MIT — veja [`LICENSE`](./LICENSE).
