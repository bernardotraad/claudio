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

## Etapas (3 marcos)
1. **Selects limpos:** `media_index(action="folder")` → `media_index(action="describe")` (decupagem 2×2 na 3060) → `analyze_takes` nas falas + `analyze_broll` nos apoios (priorize `hero=True` / ★4–5; nunca use planos com nota ≤ 2).
2. **Escaleta:** proponha a ordem das falas (gancho ≤ 3 s → desenvolvimento → prova/CTA) e quais apoios entram em cada ideia.
3. **Rough Cut:** `premiere_build_sequence(storyboard=True)` com V1 falas (usando `audio_lead_s`/`audio_tail_s` para J/L-cut suave) + V2 b-roll cobrindo ~35% com `face_aware_reframe` + `alternates` nos pontos duvidosos + música com ducking. Olhe o **Cut-Edge Strip (IN·MID·OUT)** e corrija qualquer `editorial_warnings`.
4. `audio_tools(action="clean_speech")` se houver pausas/hesitações longas.
5. `captions` em 2 rodadas (SRT para revisão na C1 → overlay alpha ou MOGRT).
6. `premiere_qc(platform="reels")`.

## Regras de gosto
- Gancho forte nos primeiros 3 segundos; nunca abra com "então" ou preparação.
- Nunca o mesmo ângulo seco duas vezes seguidas (cubra jump cut com b-roll ou zoom 107,5%).
- Varie escala de plano no b-roll (`aberto → médio → detalhe`) e não choque movimentos opostos (`pan_l` → `pan_r`).
- Cortes limpos no respiro da voz sem comer fim de palavra.
