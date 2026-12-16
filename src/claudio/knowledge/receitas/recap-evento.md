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

## Etapas
1. `media_index` + `analyze_music` (downbeats, seções e drop).
2. `analyze_broll` + `media_search` para separar melhores planos estáveis, nítidos e com energia.
3. Gancho forte no início; restante em ordem cronológica crescendo até o drop.
4. `premiere_build_sequence` com `cut_on="beat"`.
5. `premiere_qc`.
