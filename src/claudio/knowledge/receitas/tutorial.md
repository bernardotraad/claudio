---
nome: tutorial
titulo: Tutorial / aula / gravação de tela
quando: alguém ensinando algo — gravação de tela, mãos na bancada ou pessoa explicando para a câmera — com retakes e pausas para pensar
padroes: {"aspect": "16:9", "duracao": "o necessário", "pace": "medium", "legendas": "srt separado", "musica": "baixa ou nenhuma", "cut_on": "none"}
verificar: {"plataforma": "youtube", "gancho_s": 2.0}
entregas: ["timeline", "legendas_srt"]
ferramentas: ["media_index", "analyze_takes", "media_search", "media_inspect", "premiere_build_sequence", "audio_tools", "overlays", "captions", "premiere_qc"]
---

## Brief

1. O que a pessoa aprende ao fim do vídeo (uma frase) e para quem é (iniciante, avançado).
2. Roteiro ou lista de passos: se existir, peça; sem ele, confira se nenhum passo ficou de fora.
3. Material: gravação de tela, câmera no rosto, câmera nas mãos — se o rosto entra em PiP ou alternando.
4. Textos na tela: títulos de cada passo, destaques ("clique aqui"), atalhos de teclado.

## Etapas

1. `media_index` em todo o material (incluindo vocabulário técnico e nomes de menus).
2. `analyze_takes` (melhor take = último completo, takes criticados fora) e `media_search(kind='speech')` para achar cada passo do roteiro.
3. Monte na ordem dos passos: um bloco por passo, fala inteira e o que se vê na tela no mesmo instante, conferindo emendas em `media_inspect(view='timeline_strip')`.
4. Detalhe pequeno em tela cheia: use `reframe` (`subject_x`, `subject_y`, `zoom`) focado no menu/campo/código, conferido em `media_inspect(view='reframe_preview')`.
5. `premiere_build_sequence(storyboard=True)` com `cut_on: "none"` → OLHAR storyboard → importar.
6. Títulos dos passos: `overlays(action='craft_rules')` → `overlays(action='render_html')` em trilha nova.
7. Limpeza pós-revisão: `audio_tools(action='clean_speech', pace='medio', screen=True)` — pausa com a tela mudando (digitando, carregando, resultado aparecendo) fica preservada; só sai silêncio com tela parada. Para câmera na pessoa (não tela), use `screen=False`.

## Legendas

Termos técnicos, nomes de menus e atalhos escritos exatamente como aparecem na tela.

## Regras de gosto

- Nunca cortar enquanto a tela mostra o resultado de uma ação: a pessoa precisa ver o que aconteceu.
- Erro e correção ao vivo só ficam se ensinam algo; senão, sai o erro e fica o acerto.
- Cada passo começa dizendo o que vai fazer e termina mostrando o resultado.
- Texto na tela fica tempo suficiente para ler duas vezes.
