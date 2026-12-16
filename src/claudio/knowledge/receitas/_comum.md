---
nome: _comum
titulo: Regras comuns a toda montagem
---

## Papel
A entrega é uma TIMELINE no Premiere Pro (via plugin UXP ou FCP7 XML validado) que o editor revisa e finaliza (cor/LUT, efeitos, export). Nunca renderize o vídeo final sem autorização explícita. Decida sempre por evidência (transcrição, qualidade medida, imagens olhadas com `media_inspect`), nunca pelo nome do arquivo.

## Começo
1. `media_index` na pasta de brutos logo no início (persiste no SQLite do job com fingerprint por conteúdo).
2. `client_profile` se houver cliente conhecido (herda vocabulário, receita, formato e estilo de legenda).
3. Para múltiplas câmeras ou gravadores externos: `premiere_sync_multicam` primeiro.

## Decupagem com os olhos
- Use `media_inspect` (`contact_sheet`, `timeline_strip`, `frames`, `reframe_preview`) antes de fechar cortes.
- Material em log (S-Log, C-Log, BMD Film) parece lavado de propósito: julgue foco, enquadramento e ação; a cor fica com o editor.

## Entregar no Premiere
- Uma sequência flat (nunca aninhar sequências).
- Para ajustes cirúrgicos na sequência ativa: `premiere_ops` (transação atômica com Ctrl+Z, sem destruir Adjustment Layers nem MOGRTs).
- Para novas montagens completas: `premiere_build_sequence` (passa pelo validador de IR: mixed FPS, rotação em V1/V2+, escala de stills e links por trilha).
- Overlays, legendas e trilhas entram sempre em trilha NOVA acima das ocupadas.

## Fechar
- `premiere_qc` antes de exportar; ofereça os apontamentos como marcadores na timeline.
