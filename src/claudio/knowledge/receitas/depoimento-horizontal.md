---
nome: depoimento-horizontal
titulo: Depoimento horizontal (16:9)
quando: depoimento ou entrevista para YouTube, site, apresentação ou institucional, em 16:9, normalmente mais longo que o vertical e com uma ou duas câmeras por pessoa
padroes: {"aspect": "16:9", "duracao": 120, "pace": "calm", "legendas": "srt separado", "musica": "baixa, sob a fala", "cut_on": "none"}
verificar: {"plataforma": "youtube", "gancho_s": 2.0}
entregas: ["selects", "timeline", "legendas_srt"]
ferramentas: ["media_index", "premiere_sync_multicam", "media_search", "media_inspect", "analyze_takes", "analyze_broll", "analyze_music", "premiere_build_sequence", "audio_tools", "overlays", "captions", "premiere_qc"]
---

## Brief

1. IDEIA (mensagem livre): do que se trata, a mensagem principal, falas/pessoas obrigatórias, quem assiste e onde passa (YouTube, site, telão, apresentação).
2. AJUSTES: duração (60 · 90 · 120 · 180+ s) · câmeras (uma · plano aberto + fechado por pessoa) · legendas (.srt separado · queimadas discretas · não).
3. IDENTIFICAÇÃO: nome e cargo de cada pessoa para o lower third, escritos conforme o perfil do cliente (`client_profile`).
4. MÚSICA: faixa calma, sem drop, baixa por baixo da fala. Sem música também funciona bem para institucional.
5. ABERTURA E FECHAMENTO: abre com b-roll + a frase mais forte, ou com a pessoa direto · cartela final/logo.

## Etapas (3 marcos)

1. Duas câmeras na mesma pessoa (aberto + fechado) ou gravador externo: `premiere_sync_multicam(action='sync', correct_drift=True)`.
2. **Selects limpos:** `media_index(action='folder')` → `media_index(action='describe')` (tira 2×2 na 3060 com `gemma4:12b`) → `analyze_takes` (melhor take = normalmente o último completo; take criticado fora) · `media_search(kind='speech'|'visual'|'people')` · `analyze_broll` (só sub-trechos limpos, priorizando ★4–5).
3. **Escaleta / Paper Edit:** proponha a estrutura (abertura → blocos por tema → fechamento → cartela) e quais apoios cobrem cada ideia antes de montar a timeline.
4. **Rough Cut:** `premiere_build_sequence(storyboard=True)` com `cut_on: "none"`, **J/L-cuts** (`audio_lead_s`/`audio_tail_s` entre 0,4 e 1,0 s) e `alternates` para 2º ângulo ou plano alternativo → OLHAR o **Cut-Edge Strip (IN·MID·OUT)** e resolver `editorial_warnings` → importar no Premiere.
5. LOWER THIRDS: `overlays(action='craft_rules')` → `overlays(action='lower_third')` (3–4 s, .mov com alpha na trilha nova do topo, na primeira vez que cada pessoa aparece).
6. Revisão de fala: `audio_tools(action='clean_speech', pace='medio')` (ou `solto` se a pessoa fala pausadamente); zoom só se pedido, nunca no lugar da segunda câmera.

## Legendas

Para YouTube/site o padrão é `.srt` separado (`captions(action='srt')`) para subir na plataforma, não queimado. Se queimar, estilo discreto embaixo, frase inteira por bloco.

## Regras de gosto

- A fala respira: pausas naturais ficam, o horizontal é visto com atenção.
- Troca de ângulo tem motivo (ideia nova, ênfase, esconder corte), não acontece por tempo.
- B-roll mostra o que a fala diz no momento exato e dura o suficiente para ser lido (≥ 3 s).
- Lower third uma vez por pessoa, longe de corte de câmera.
- Regras do cliente (`client_profile`) valem acima destas.
