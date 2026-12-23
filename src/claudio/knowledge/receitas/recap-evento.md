---
nome: recap-evento
titulo: Recap de evento / Aftermovie
quando: melhores momentos de um evento, festa ou show cortados no tempo da música
padroes: {"aspect": "9:16", "duracao": 45, "pace": "fast", "musica": true}
botao: {"rotulo": "Recap de evento", "dica": "Aftermovie no beat da música"}
verificar: {"plataforma": "reels"}
---

## Brief
1. Duração alvo, formato (9:16 ou 16:9) e música escolhida.
2. Momentos obrigatórios (palco, público, marca, fechamento).

## Etapas (3 marcos)
1. **Selects limpos & Mapa musical:** `media_index(action="folder")` → `media_index(action="describe")` (tira 2×2 na 3060 filtrando tremido/desfocado e marcando *hero shots* ★4–5) → `analyze_music(action="map")` (downbeats, seções e drop) + `analyze_broll`.
2. **Escaleta por ato musical:** proponha o arco antes de montar — abertura (gancho forte + ambientação calma) → construção (ritmo médio, alternando `aberto ↔ médio ↔ detalhe`) → **drop** (guarde os melhores *hero shots* ★5 aqui, 1–2 tempos cada) → fechamento desacelerando.
3. **Primeira versão automática (opcional):** `premiere_build_sequence(edit={"mode": "recap", "name": ..., "music": {"path": ...}, "duration": 45, "pace": "fast"}, job_root=...)` escolhe os melhores momentos, espalha pelos clipes e corta na batida.
4. **Rough Cut:** `premiere_build_sequence(storyboard=True)` com `cut_on="beat"`, `shot_scale` e `camera_motion` preenchidos em cada plano, e `alternates` nos melhores momentos para o editor escolher em 1 clique. Olhe o **Cut-Edge Strip (IN·MID·OUT)** e elimine choques de movimento (`motion_clash`).
5. `premiere_qc`.

## Regras de gosto
- Movimento conversa com movimento: não cole `pan_l` direto em `pan_r`.
- Guarde o plano mais forte (★5) para o drop; nunca repita o mesmo plano.
- Termine no último tempo forte da música, deixando a imagem respirar no fechamento.
