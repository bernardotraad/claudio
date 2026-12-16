---
nome: curta-narrativo
titulo: Cena / curta narrativo
quando: ficção ou cena roteirizada gravada em takes, com claquete falada ("cena 3, take 2… ação… corta")
padroes: {"aspect": "16:9", "audio": "dialogue", "cut_on": "none", "musica": "depois do corte"}
verificar: {}
entregas: ["selects", "timeline"]
ferramentas: ["media_index", "analyze_takes", "media_inspect", "media_search", "premiere_build_sequence", "premiere_qc"]
---

## Brief

1. Roteiro: o editor tem o roteiro ou a decupagem técnica? Peça; sem ele, a ordem vem das claquetes.
2. Entrega: só selects por cena · primeiro corte da cena · o curta inteiro.
3. Formato e música (normalmente entra depois do corte, não dita o ritmo).

## Etapas

1. `media_index` em todo o material → `analyze_takes` para separar takes por cena/fala, marcar takes abortados ("peraí", "de novo") e ranquear a atuação.
2. Clipes sem claquete ficam à parte (b-roll, bastidores, conversa).
3. Primeiro corte: na ordem do roteiro, o melhor take de cada plano (`prefer='last'` favorece os últimos completos), conferindo emendas de fala com `media_inspect(view='timeline_strip')` e continuidade visual com `media_inspect(view='contact_sheet')`.
4. `premiere_build_sequence(storyboard=True)` com `cut_on: "none"` → OLHAR storyboard → importar → `premiere_qc`.

## Regras de gosto

- A atuação manda: um take com fala ligeiramente diferente do roteiro e atuação melhor ganha (mostre a diferença).
- Continuidade: confira posição de objetos, mãos e olhar entre planos da mesma cena.
- Respeite o eixo; se o material quebrar o eixo, avise em vez de esconder.
- Sem música por cima no primeiro corte, salvo se o editor pedir.
