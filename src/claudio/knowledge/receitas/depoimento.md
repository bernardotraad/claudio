---
nome: depoimento
titulo: Depoimento / Reels com b-roll (vertical)
quando: uma ou mais pessoas falando para a câmera com material de apoio para redes sociais
padroes: {"aspect": "9:16", "duracao": 45, "pace": "medium", "legendas": "social", "musica": true}
verificar: {"plataforma": "reels"}
---

## Brief
1. Mensagem central / CTA e quem assiste.
2. Falas obrigatórias, ordem e duração alvo.
3. Trilha sonora (mood ou arquivo) e cartela final.

## Etapas
1. `media_index` nos brutos + `analyze_takes` nas falas + `analyze_broll` nos apoios.
2. Escolher melhores takes (último completo vence; descartar takes criticados pelo falante).
3. `premiere_build_sequence` com V1 falas + V2 b-roll cobrindo ~35% (face-aware reframe) + música com ducking.
4. `audio_tools(action="clean_speech")` se houver pausas/hesitações longas.
5. `captions` em 2 rodadas (SRT para revisão na C1 → overlay alpha ou MOGRT).
6. `premiere_qc(platform="reels")`.

## Regras de gosto
- Gancho forte nos primeiros 3 segundos.
- Nunca o mesmo ângulo seco duas vezes seguidas (cubra jump cut com b-roll ou zoom 107,5%).
- Cortes limpos no respiro da voz sem comer fim de palavra.
