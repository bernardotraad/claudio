---
nome: podcast
titulo: Podcast / videocast
quando: conversa gravada com uma câmera por pessoa (ou um plano aberto) e um microfone por pessoa; episódio inteiro para YouTube, às vezes com cortes depois
padroes: {"aspect": "16:9", "duracao": "episódio inteiro", "pace": "calm", "legendas": "srt separado", "musica": "vinheta de abertura e fechamento", "cut_on": "none"}
verificar: {"plataforma": "youtube"}
entregas: ["synced_sequence", "timeline", "legendas_srt"]
ferramentas: ["media_index", "premiere_sync_multicam", "media_search", "audio_tools", "captions", "premiere_qc"]
---

## Brief

1. Quem está no episódio: nome de cada pessoa, qual câmera mostra quem (e qual é o plano aberto) e qual microfone é de quem. Se o editor não souber, descubra com `media_search(kind='people', board=True)` e salve os nomes com `media_search(kind='name_people')`.
2. Entrega: episódio inteiro · episódio + cortes para redes (os cortes seguem `cortes-de-video-longo`).
3. Abertura e fechamento: vinheta, gancho com a melhor fala antes da vinheta, ou direto na conversa.
4. Limpeza: só tempo morto (`pace='solto'`) · ritmo de conversa (`medio`) · enxuto (`apertado`). Em podcast o padrão é `solto`.

## Etapas

1. `media_index` em tudo (câmeras e gravadores) e `premiere_sync_multicam(action='sync', correct_drift=True)`.
2. `premiere_sync_multicam(action='autocut', cameras={trilha: [pessoas]}, mics={pessoa: trilha})`: troca de câmera por microfone ativo, plano aberto em falas cruzadas e pausas longas, câmeras originais desativadas logo abaixo, numa duplicata da sequência aberta, para trocar em 1 clique.
3. Após revisão do corte de câmera: `audio_tools(action='clean_speech', pace=...)`. Notas faladas para o editor ("editor, …", "vou de novo") saem com marcador.
4. Legendas: `.srt` separado (`captions(action='srt')`) para YouTube.
5. `premiere_qc(action='qc', platform='youtube')`: conferir loudness, picos e níveis de fala entre participantes.

## Regras de gosto

- Quem fala aparece; reação de quem escuta só quando conta algo (riso, surpresa).
- Nunca cortar no meio da frase de quem fala para mostrar outra pessoa.
- Pausa de pensamento faz parte da conversa: limpe tempo morto, não a respiração.
- Níveis de voz das pessoas equilibrados entre si; música de vinheta nunca por baixo da conversa.
