#!/usr/bin/env python3
"""Retreino incremental do LoRA do ndc-aimodel (nível 2). Chamado por 'ndc retreinar'.

Por omissão só PREPARA (nada é treinado nem alterado). Com --treinar:
  1. mistura os exemplos confirmados novos com exemplos antigos (replay);
  2. continua o adapter atual com taxa de aprendizagem baixa, numa pasta nova;
  3. avalia o atual e o novo no mesmo test.jsonl fixo;
  4. só substitui o atual (com cópia de segurança) se o novo ganhar.
"""
import argparse, hashlib, json, math, os, platform, random, shutil, subprocess, sys, tempfile, time
from pathlib import Path

HERE = Path(__file__).resolve().parent
ENTRADA = ("entrada", "input", "texto", "original", "rascunho")
SAIDA = ("saida", "saída", "output", "resposta", "aprovado", "confirmado")


def die(msg):
    print(f"retreinar: {msg}", file=sys.stderr); sys.exit(1)


def ler(p):
    with open(p, encoding="utf-8") as f:
        return [json.loads(l) for l in f if l.strip()]


def escrever(p, regs):
    with open(p, "w", encoding="utf-8") as f:
        for r in regs:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")


def h(linha):
    return hashlib.sha256(linha.strip().encode("utf-8")).hexdigest()[:16]


def ocupado():
    if os.environ.get("NDC_TEST") == "1":
        return []
    if platform.system() != "Darwin" or platform.machine() != "arm64":
        die("só corre em macOS Apple Silicon")
    achados = []
    for nome in ("ollama", "LM Studio", "mlx_lm.server", "mlx_server.py", "Archicad", "ARCHICAD"):
        r = subprocess.run(["pgrep", "-if", nome], capture_output=True, text=True)
        if r.stdout.strip():
            achados.append(nome)
    return achados


def prefixo_comum(textos):
    p = os.path.commonprefix(textos)
    return p


def sufixo_comum(textos):
    return os.path.commonprefix([t[::-1] for t in textos])[::-1]


def modelo_de_pedido(train):
    """Aprende o molde do pedido a partir do treino: prefixo e sufixo comuns do texto do utilizador."""
    if "messages" in train[0]:
        sistema = next((m["content"] for m in train[0]["messages"] if m.get("role") == "system"), None)
        users = [next(m["content"] for m in r["messages"] if m["role"] == "user") for r in train]
        formato = "messages"
    elif "prompt" in train[0]:
        sistema, users, formato = None, [r["prompt"] for r in train], "prompt"
    else:
        die("train.jsonl: formato não suportado (esperado 'messages' ou 'prompt'/'completion')")
    pre, suf = prefixo_comum(users), sufixo_comum(users)
    # o molde acaba numa quebra de linha: evita absorver o início/fim comum dos textos
    if "\n" in pre:
        pre = pre[: pre.rindex("\n") + 1]
    if "\n" in suf:
        suf = suf[suf.index("\n"):]
    if len(pre) + len(suf) < 20:
        die("não consegui aprender o molde do pedido a partir do treino (pouco texto fixo comum). "
            "Indique-o com --molde-pre e --molde-suf.")
    return formato, sistema, pre, suf


def para_treino(ex, formato, sistema, pre, suf):
    ent = next((ex[k] for k in ENTRADA if isinstance(ex.get(k), str)), None)
    sai = next((ex[k] for k in SAIDA if isinstance(ex.get(k), str)), None)
    if ent is None or sai is None:
        die(f"esquema de local_exemplos.jsonl não reconhecido (chaves: {sorted(ex)})")
    pedido = f"{pre}{ent}{suf}"
    if formato == "messages":
        msgs = ([{"role": "system", "content": sistema}] if sistema else []) + \
               [{"role": "user", "content": pedido}, {"role": "assistant", "content": sai}]
        return {"messages": msgs}
    return {"prompt": pedido, "completion": sai}


def main():
    a = argparse.ArgumentParser()
    a.add_argument("--home", default=os.environ.get("NDC_HOME", str(Path.home() / ".cache/nuno-llm")))
    a.add_argument("--tools", default=os.environ.get("NDC_TOOLS_DIR", str(Path.home() / "Documents/ArchicadAPI/ClaudeTools")))
    a.add_argument("--min-novos", type=int, default=30)
    a.add_argument("--replay", type=int, default=3, help="exemplos antigos por exemplo novo")
    a.add_argument("--epocas", type=float, default=3.0)
    a.add_argument("--lr", default="5e-6")
    a.add_argument("--treinar", action="store_true")
    a.add_argument("--molde-pre"); a.add_argument("--molde-suf")
    a = a.parse_args()

    home, tools = Path(a.home), Path(a.tools)
    dados, adapters = home / "data", home / "adapters"
    exemplos = tools / "scripts/data/local_exemplos.jsonl"
    estado_f = home / "retreino_estado.json"
    py = home / "venv/bin/python"
    for p in (dados / "train.jsonl", dados / "valid.jsonl", dados / "test.jsonl",
              adapters / "adapters.safetensors", exemplos):
        if not p.exists():
            die(f"em falta: {p}")

    estado = json.loads(estado_f.read_text()) if estado_f.exists() else {"usados": []}
    linhas = [l for l in exemplos.read_text(encoding="utf-8").splitlines() if l.strip()]
    novos = [(h(l), json.loads(l)) for l in linhas if h(l) not in set(estado["usados"])]
    print(f"exemplos confirmados novos: {len(novos)} (mínimo {a.min_novos})")
    if len(novos) < a.min_novos:
        die(f"poucos exemplos novos; entretanto o nível 1 (regras e exemplos no pedido) cobre as correções")

    train = ler(dados / "train.jsonl")
    formato, sistema, pre, suf = modelo_de_pedido(train)
    if a.molde_pre is not None: pre = a.molde_pre
    if a.molde_suf is not None: suf = a.molde_suf
    novos_t = [para_treino(ex, formato, sistema, pre, suf) for _, ex in novos]
    rnd = random.Random(0)
    replay = rnd.sample(train, min(len(train), a.replay * len(novos_t)))
    mistura = novos_t + replay
    rnd.shuffle(mistura)
    iters = max(30, math.ceil(a.epocas * len(mistura) / 4))

    print(f"formato: {formato}; molde aprendido: prefixo {len(pre)} car., sufixo {len(suf)} car.")
    print(f"mistura: {len(novos_t)} novos + {len(replay)} antigos = {len(mistura)}; {iters} passos; lr {a.lr}")
    print("--- exemplo de treino gerado (confirme que o molde está certo):")
    print(json.dumps(novos_t[0], ensure_ascii=False, indent=1)[:1200])
    if not a.treinar:
        print("\n(modo preparar: nada foi treinado nem alterado. Use --treinar para continuar.)")
        return

    em_uso = ocupado()
    if em_uso:
        die("feche primeiro: " + ", ".join(em_uso) + " (memória; o 1.º treino já falhou por isto)")
    if not py.exists():
        die(f"em falta: {py}")

    ts = time.strftime("%Y%m%d-%H%M%S") + f"-{os.getpid()}"
    tmp = Path(tempfile.mkdtemp(prefix=f"retreino-{ts}-", dir=home))
    (tmp / "data").mkdir()
    escrever(tmp / "data/train.jsonl", mistura)
    shutil.copy(dados / "valid.jsonl", tmp / "data/valid.jsonl")
    shutil.copy(dados / "test.jsonl", tmp / "data/test.jsonl")
    novo = tmp / "adapter-novo"
    base = home / "base-4bit"
    cfg = HERE / "lora.yaml"
    cmd = [str(py), "-m", "mlx_lm", "lora", "--config", str(cfg), "--model", str(base), "--train",
           "--data", str(tmp / "data"), "--adapter-path", str(novo),
           "--resume-adapter-file", str(adapters / "adapters.safetensors"),
           "--iters", str(iters), "--learning-rate", a.lr, "--batch-size", "4", "--save-every", "50"]
    print("treino:", " ".join(cmd))
    if subprocess.run(cmd).returncode != 0 or not (novo / "adapters.safetensors").exists():
        die(f"o treino falhou; o adapter atual não foi alterado (ver {tmp})")

    prob = tools / "scripts/data/proibidas.txt"
    av = [str(py), str(HERE / "avaliar.py")]
    extra = ["--proibidas", str(prob)] if prob.exists() else []
    for nome, ad in (("atual", adapters), ("novo", novo)):
        r = subprocess.run(av + ["gerar", "--model", str(base), "--adapter", str(ad),
                                 "--data", str(dados / "test.jsonl"), "--out", str(tmp / f"{nome}.json")] + extra)
        if r.returncode != 0:
            die(f"a avaliação '{nome}' falhou; o adapter atual não foi alterado (ver {tmp})")
    ganha = subprocess.run([sys.executable, str(HERE / "avaliar.py"), "comparar",
                            str(tmp / "atual.json"), str(tmp / "novo.json")]).returncode == 0
    if not ganha:
        print(f"adapter atual mantido. Resultados em {tmp}. Os exemplos continuam por usar.")
        sys.exit(1)

    backup = home / f"adapters-backup-{ts}"
    shutil.copytree(adapters, backup)
    for f in ("adapters.safetensors", "adapter_config.json"):
        if (novo / f).exists():
            shutil.copy(novo / f, adapters / f)
    estado["usados"] += [x for x, _ in novos]
    estado_f.write_text(json.dumps(estado))
    print(f"adotado. Cópia de segurança do anterior: {backup}")


if __name__ == "__main__":
    main()
