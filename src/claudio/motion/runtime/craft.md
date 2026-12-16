# Regras de acabamento para overlays e legendas (Cláudio v2)

- **Fundo sempre transparente:** overlays entram em uma trilha NOVA acima de tudo no Premiere (nunca substituem a imagem nem renderizam o vídeo final).
- **Safe zones obrigatórias (`SB`):** respeite margens de Reels/TikTok/Shorts (`top 260 px`, `bottom 460 px`, `sides 150 px` em 1080×1920) para não brigar com ícones e legenda da plataforma.
- **Tempo de leitura obrigatório:** segure qualquer frase/título por no mínimo `palavras / 3 + 0.5 s` (`readingTime(texto)` no `kit.js`) — nunca pisque copy mais rápido do que um humano lê no celular.
- **Zero placas ou pílulas gratuitas:** não jogue retângulo escuro ou pílula atrás do texto só por costume. Prefira tipografia limpa com sombra editorial (`text-shadow` macia); só use placa quando o contraste cair abaixo de **7:1** (títulos/copy) ou **4.5:1** (legendas/UI).
- **Higiene tipográfica:** sem *eyebrows*/kickers genéricos em caixa alta espaçada, sem gradiente roxo-azul "cara de SaaS", sem ALL CAPS berrando fora do estilo `bold`. Cor de acento vem da marca do cliente em no máximo **10% do quadro**.
- **Hierarquia limpa:** no máximo 1 linha por bloco em vertical social (`social`, `bold`, `box`), até 2 linhas em `minimal` horizontal. Centralize assinaturas pelo **centro óptico** dentro de `SB`.
- **Disciplina de movimento:** separe início, pico de velocidade e acomodação usando `E.arrive` (chegada exponencial sem quicar), `E.settle` (curva S suave), `travel(t, a, b)` e `arc(p, p0, p1, p2)`. Nunca pare bruscamente em curva linear; deixe um respiro limpo (0.3–1.0 s parado) antes de sair, sem *flicker* no último frame.
- **Animação determinística:** `seek(t)` é função pura de `t` em segundos (nunca `Date.now()` nem `setTimeout`), permitindo renderização paralela e deduplicação de frames idênticos.
- **Componentes nativos no `kit.js`:** `Captions`, `LowerThird`, `EndCard`, `RiseLine` (revelação com máscara na linha de base), `SplitWord` (entrada cinética palavra por palavra com destaque de acento) e `MarkPhrase` (marca-texto animado sobre a palavra-chave) — todos 100% compatíveis com `overlays(action="kinetic" | "render_html")` e `motion-designer`.
