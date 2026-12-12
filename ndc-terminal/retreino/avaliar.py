#!/usr/bin/env python3
"""Avaliação do ndc-aimodel sobre um conjunto fixo (test.jsonl, 53 exemplos).

  avaliar.py gerar    --model DIR [--adapter DIR] --data test.jsonl --out res.json [--proibidas f.txt]
  avaliar.py comparar atual.json novo.json

'gerar' corre com o python do venv (precisa de mlx_lm, só macOS arm64).
'comparar' só usa a biblioteca padrão. Devolve 0 se o novo ganha, 1 se não.

Métricas (mesma definição para os dois modelos; não coincide necessariamente com
a do avaliar.py original, por isso só se comparam resultados desta ferramenta):
  semelhanca    média de difflib.SequenceMatcher entre saída e texto aprovado
  numeros       nº de exemplos em que todos os números do pedido estão na saída
  proibidas     nº de exemplos com algum termo do ficheiro de vocabulário proibido
  comprimento   razão média len(saída)/len(aprovado)
Regra de adoção: semelhança >= atual + 0.01, numeros >= atual, proibidas <= atual.
"""
import argparse, difflib, json, re, statistics, sys

NUM = re.compile(r"\d+(?:[.,]\d+)?")


def ler(caminho):
    with open(caminho, encoding="utf-8") as f:
        return [json.loads(l) for l in f if l.strip()]


def separar(reg):
    """Devolve (mensagens_do_pedido | prompt_str, referencia, texto_do_pedido)."""
    if "messages" in reg:
        m = reg["messages"]
        if not m or m[-1].get("role") != "assistant":
            raise ValueError("último elemento de 'messages' não é do assistente")
        pedido = [x for x in m[:-1]]
        user = next((x["content"] for x in reversed(pedido) if x.get("role") == "user"), "")
        return pedido, m[-1]["content"], user
    if "prompt" in reg and "completion" in reg:
        return reg["prompt"], reg["completion"], reg["prompt"]
    raise ValueError("formato não suportado (esperado 'messages' ou 'prompt'/'completion')")


def metricas(registos):
    sims, comp, nums_ok, proib = [], [], 0, 0
    for r in registos:
        sims.append(difflib.SequenceMatcher(None, r["saida"], r["ref"]).ratio())
        comp.append(len(r["saida"]) / max(1, len(r["ref"])))
        if all(n in set(NUM.findall(r["saida"])) for n in set(NUM.findall(r["pedido"]))):
            nums_ok += 1
        if r.get("proibida"):
            proib += 1
    return {"n": len(registos), "semelhanca": round(statistics.mean(sims), 4),
            "numeros": nums_ok, "proibidas": proib,
            "comprimento": round(statistics.mean(comp), 3)}


def gerar(a):
    from mlx_lm import generate, load  # só no venv, macOS arm64
    modelo, tok = load(a.model, adapter_path=a.adapter) if a.adapter else load(a.model)
    termos = []
    if a.proibidas:
        termos = [l.strip().lower() for l in open(a.proibidas, encoding="utf-8") if l.strip() and not l.startswith("#")]
    out = []
    for reg in ler(a.data):
        pedido, ref, texto = separar(reg)
        prompt = tok.apply_chat_template(pedido, add_generation_prompt=True, tokenize=False) if isinstance(pedido, list) else pedido
        saida = generate(modelo, tok, prompt=prompt, max_tokens=a.max_tokens, verbose=False).strip()
        out.append({"pedido": texto, "ref": ref, "saida": saida,
                    "proibida": any(t in saida.lower() for t in termos)})
    res = {"modelo": a.model, "adapter": a.adapter, "metricas": metricas(out), "registos": out}
    json.dump(res, open(a.out, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    print(json.dumps(res["metricas"], ensure_ascii=False))


def comparar(atual, novo):
    A = json.load(open(atual, encoding="utf-8"))["metricas"]
    N = json.load(open(novo, encoding="utf-8"))["metricas"]
    if A["n"] != N["n"]:
        print(f"avaliar: conjuntos de tamanho diferente ({A['n']} vs {N['n']}); não comparável", file=sys.stderr)
        return 2
    print(f"{'':12}{'atual':>9}{'novo':>9}")
    for k in ("semelhanca", "numeros", "proibidas", "comprimento"):
        print(f"{k:12}{A[k]:>9}{N[k]:>9}")
    ganha = N["semelhanca"] >= A["semelhanca"] + 0.01 and N["numeros"] >= A["numeros"] and N["proibidas"] <= A["proibidas"]
    print("RESULTADO:", "o novo ganha" if ganha else "o novo NÃO ganha; manter o atual")
    return 0 if ganha else 1


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    s = p.add_subparsers(dest="cmd", required=True)
    g = s.add_parser("gerar")
    g.add_argument("--model", required=True); g.add_argument("--adapter")
    g.add_argument("--data", required=True); g.add_argument("--out", required=True)
    g.add_argument("--proibidas"); g.add_argument("--max-tokens", type=int, default=800)
    c = s.add_parser("comparar"); c.add_argument("atual"); c.add_argument("novo")
    a = p.parse_args()
    if a.cmd == "gerar":
        gerar(a)
    else:
        sys.exit(comparar(a.atual, a.novo))
