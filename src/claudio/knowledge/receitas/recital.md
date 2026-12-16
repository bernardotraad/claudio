---
nome: recital
titulo: Recital / Apresentação por aluno (vertical)
quando: apresentações individuais com câmera(s), gravador longo, fotos e lettering de aluno/música
padroes: {"aspect": "9:16", "duracao": 45, "pace": "calm", "musica": false}
verificar: {"plataforma": "reels"}
---

## Brief
1. Lista de alunos, nomes das peças e ordem.
2. Fotos a incluir (com `fit_mode="cover"` ou `"contain"`) e cartão final com logos.

## Etapas
1. Sincronizar cada clipe contra o gravador longo usando `analyze_music` / `sync_audio` (sem limite de ±120 s).
2. Selecionar trecho clímax + aplauso final com fade de entrada/saída no áudio master.
3. Intercalar fotos em V2 com escala/centro resolvidos pelo TimelineIR.
4. Gerar lower third do aluno/música via `overlays` + cartão final.
5. `premiere_qc(platform="reels")`.
