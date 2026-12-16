# Regras de acabamento para overlays e legendas (Cláudio v2)

- **Fundo sempre transparente:** overlays entram em uma trilha NOVA acima de tudo no Premiere (nunca substituem a imagem nem renderizam o vídeo final).
- **Safe zones obrigatórias (`SB`):** respeite margens de Reels/TikTok/Shorts (`top 260 px`, `bottom 460 px`, `sides 150 px` em 1080×1920) para não brigar com ícones e legenda da plataforma.
- **Hierarquia limpa:** no máximo 1 linha por bloco em vertical social (`social`, `bold`, `box`), até 2 linhas em `minimal` horizontal. Contraste mínimo 4.5:1 sobre qualquer fundo (sombra suave ou placa escura semitransparente).
- **Animação determinística:** `seek(t)` é função pura de `t` em segundos (nunca `Date.now()` nem `setTimeout`), permitindo renderização paralela e deduplicação de frames idênticos.
- **Compatibilidade com `motion-designer`:** qualquer cena/lower-third/cartela escrita com `W, H, SB, ZONES, E, seg, clamp, lerp, spr, fade, T, div` roda direto em `overlays(action="render_html")` na resolução nativa da sequência (2× em 4K).
