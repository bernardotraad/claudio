---
nome: cortes-de-video-longo
titulo: Cortes de um vídeo longo (shorts / reels)
quando: um vídeo longo já gravado ou publicado — podcast, palestra, live, entrevista — de onde saem vários vídeos curtos verticais
padroes: {"aspect": "9:16", "duracao": 45, "pace": "fast", "legendas": "social", "musica": "não", "cut_on": "none", "quantidade": 5}
verificar: {"plataforma": "reels", "gancho_s": 0.5}
entregas: ["timeline", "legendas_srt"]
ferramentas: ["media_index", "media_search", "media_inspect", "premiere_build_sequence", "audio_tools", "captions", "premiere_qc"]
---

## Brief

1. Quantos cortes (3 · 5 · 10) e de quanto tempo (15–30 · 30–60 · até 90 s).
2. Destino (Reels · TikTok · Shorts) e objetivo: crescer (opinião forte), ensinar (dica completa), vender (prova, resultado, CTA).
3. Algum trecho obrigatório ou proibido.

## Etapas

1. `media_index` no vídeo longo → `media_search(kind='speech'|'people')` para localizar os melhores momentos.
2. Proponha o DOBRO de candidatos em tabela: tempo, primeira frase (gancho), ideia em uma linha, duração, por que funciona sozinho. O editor escolhe antes de montar.
3. Cada corte precisa ficar de pé sozinho: abre numa frase que prende sem contexto (se a melhor frase está no meio, abra com ela) e fecha numa conclusão.
4. Vertical a partir de 16:9: confira o enquadramento em 2–3 instantes com `media_inspect(view='reframe_preview', aspect='9:16')`; em conversa, mude `subject_x` para o rosto de quem fala.
5. Um `premiere_build_sequence(storyboard=True)` por corte → OLHAR → importar.
6. `audio_tools(action='clean_speech', pace='apertado')` em cada corte; `audio_tools(action='add_sfx')` se o editor quiser.
7. Legendas sociais: `captions(action='preview')` → `captions(action='srt')` / `captions(action='overlay')` ou `captions(action='mogrt')`.
8. `premiere_qc(action='qc', platform='reels')` em cada corte.

## Regras de gosto

- Os primeiros 2 segundos decidem tudo: nada de "então", "bom", "como eu tava falando" abrindo um corte.
- Um corte = uma ideia. Duas ideias boas viram dois cortes.
- O rosto de quem fala fica no terço superior da tela vertical, longe da legenda.
- O corte termina na conclusão ou numa frase que dá vontade de ver o episódio inteiro.
