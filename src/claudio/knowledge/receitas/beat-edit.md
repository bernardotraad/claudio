---
nome: beat-edit
titulo: Beat edit / hype sem fala
quando: só imagem e música, sem narração nem depoimento (teaser, vídeo de produto, hype de marca, reel de lugar)
padroes: {"aspect": "9:16", "duracao": 30, "pace": "hype", "audio": "mute", "cut_on": "beat", "pace_follows_music": true}
verificar: {"plataforma": "reels"}
entregas: ["timeline"]
ferramentas: ["media_index", "analyze_broll", "media_search", "media_inspect", "analyze_music", "premiere_build_sequence", "overlays", "premiere_qc"]
---

## Brief

1. IDEIA: o que o vídeo vende ou mostra, a sensação (energia, luxo, calma, humor), quem assiste.
2. AJUSTES: formato · duração · ritmo (segue a música · rápido · hype) · textos na tela (nenhum · palavras grandes no tempo · título e CTA).
3. MÚSICA PRIMEIRO: é ela que dita a estrutura. `analyze_music(action='map')` → seções, drop, silêncios; `analyze_music(action='windows', duration=...)` → 2–3 trechos.

## Etapas

1. `analyze_broll` em cada clipe → janelas estáveis, nítidas e bem expostas.
2. `media_search(kind='visual')` para os planos que a ideia pede (em inglês) e `media_inspect(view='contact_sheet')` em cada candidato.
3. Monte o mapa: abertura calma → planos abertos e lentos; subida → mais curtos; drop → os planos mais fortes, 1–2 tempos cada.
4. `premiere_build_sequence(storyboard=True)` com `cut_on: "beat"` (ou `"downbeat"` nos trechos calmos) e cortes casados nos tempos da música → OLHAR storyboard → importar.
5. Textos: `overlays(action='craft_rules')` → `overlays(action='render_html')` em trilha nova, cravados nos acentos da música.

## Regras de gosto

- Movimento conversa com movimento: pan continua no mesmo sentido do plano seguinte, ou corta no oposto de propósito.
- O plano mais forte fica guardado para o drop.
- Nada de plano repetido; nada de plano mole no drop.
- Termina no último tempo forte da música, não no meio da frase musical.
