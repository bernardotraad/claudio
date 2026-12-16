# Cláudio, o Editor — v2

Reconstrução limpa do Cláudio focada em **confiabilidade absoluta no básico** para **Premiere Pro 25.6+**, mantendo todo o DSP validado da v1 (`multicam`, `captions`, `stereo`, `cleanup`, `music`, `takes`, `qc`).

## Arquitetura

- **Daemon local único** (`claudio daemon`, FastAPI + WebSocket em `127.0.0.1:7788`): mantém a conexão com o Premiere sempre quente, executa busca e ações determinísticas sem cold start e entrega eventos/artefatos tipados ao painel.
- **Plugin UXP nativo** (`uxp-premiere/`, Manifest v5): substitui CEP + `premiere-pro-mcp` (445 tools) + `premiere_bridge.js` + `premiere_proxy.js`. Todas as mutações rodam dentro de `project.lockedAccess()` + `project.executeTransaction()` (Ctrl+Z atômico).
- **MCP enxuto** (`claudio mcp`, **16 tools ortogonais**): ~15× menor no contexto do LLM do que a v1 (~4k tokens vs ~120k).
- **SQLite por job** (`_claudio/job.db` com FTS5 em pt-BR) + **fingerprint de conteúdo** (`xxHash64` dos primeiros 256 KB + últimos 256 KB + tamanho): moveu o job pro HD externo ou abriu no Mac? O ID bate de primeira.
- **Timeline IR tipado + serializer FCP7 XML único** (`src/claudio/timeline/`): resolve de fábrica mixed FPS (`59.94` em `23.976`), rotação em V1 e V2+, escala automática de fotos/stills (`cover` / `contain`), `<link><clipindex>` por trilha e `adopt_timeline` sem perda de camadas ou clipes repetidos.
- **Motor próprio de overlays e legendas** (`src/claudio/motion/runtime/`): `seek(t)` HTML/JS → Playwright RGBA → PNG-in-MOV (header 32-bit alpha) ou ProRes 4444. Compatível com animações da skill `motion-designer`, sem string-patch em repo externo.
- **Extras isolados** (`src/claudio/extras/`): RIFE slow-mo, Kokoro/Chatterbox TTS local e Ollama + Wake-on-LAN via Home Assistant desacoplados do núcleo.

## Como rodar

### 1. Instalar e checar ambiente
```bash
uv sync --extra dev
uv run claudio doctor
```

Para transcrição local, visão ou overlays via Playwright:
```bash
uv sync --extra all --extra dev
```

### 2. Subir o daemon local (127.0.0.1:7788)
```bash
uv run claudio daemon
```

### 3. Registrar o MCP enxuto (16 tools) no Claude Code / Antigravity
```bash
claude mcp add -s user claudio-v2 -- "$PWD/.venv/bin/claudio-mcp"
```

### 4. Carregar o plugin UXP no Premiere Pro 25.6+
```bash
cd uxp-premiere
npm install
npm run build
```
Abra o **Adobe UXP Developer Tool** → *Add Plugin* → selecione `uxp-premiere/dist/manifest.json` → *Load*. No Premiere: **Janela › Plugins › Cláudio v2**.

## Testes
```bash
uv run pytest -q
npm --prefix uxp-premiere test
```
