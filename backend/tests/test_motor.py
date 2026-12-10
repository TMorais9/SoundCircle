# Testes automáticos do motor do Circle AI (backend/ai/ai.py).
#
# Correm o motor diretamente em Python, sem servidor nem base de dados:
#   1. Interpretação de frases     -> cada frase tem os campos que se esperam (instrumentos, distrito, ...)
#   2. Otimização vs. enumeração   -> em cenários aleatórios, o branch & bound devolve as mesmas
#                                     soluções que a enumeração exaustiva de todas as soluções do CSP
#   3. Poda                        -> nós visitados e tempo com e sem poda, com o mesmo resultado
#   4. Escala                      -> tempo do motor de 100 a 2000 músicos
#
# Os catálogos de instrumentos e características vêm de db/soundcircle.sql (a base de dados de demonstração).
# Os cenários aleatórios usam uma semente fixa, por isso os números saem iguais em cada execução.
#
# Como correr (a partir de backend/):
#   python3 -m unittest discover -s tests -p "test_*.py" -v
from __future__ import annotations

import random
import re
import statistics
import sys
import time
import unittest
from pathlib import Path

BACKEND = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BACKEND / "ai"))

import ai  # noqa: E402


# -------------------------------------------------------------------------------------
# Dados de demonstração
# -------------------------------------------------------------------------------------
def _catalogo(tabela: str) -> list:
    sql = (BACKEND / "db" / "soundcircle.sql").read_text(encoding="utf-8")
    bloco = re.search(rf"INSERT IGNORE INTO {tabela} \(id, nome\) VALUES(.*?);", sql, re.S)
    return re.findall(r"\(\s*\d+\s*,\s*'([^']*)'\s*\)", bloco.group(1))


INSTRUMENTOS = _catalogo("Instrumento")
CARACTERISTICAS = _catalogo("Caracteristica")


def _musicos_aleatorios(rng: random.Random, n: int) -> list:
    musicos = []
    for i in range(n):
        instrumentos = [
            {"nome": nome, "anos_experiencia": rng.randint(0, 15), "nivel": "intermedio"}
            for nome in rng.sample(INSTRUMENTOS, rng.choice([1, 1, 2]))
        ]
        musicos.append(
            {
                "id": i + 1,
                "nome": f"Músico {i + 1}",
                "localizacao": rng.choice(ai.DISTRITOS_PT),
                "instrumentos": instrumentos,
                "caracteristicas": rng.sample(CARACTERISTICAS, rng.randint(0, 6)),
                # como no controller: os anos gerais são os do instrumento com menos anos
                "anos_experiencia": min(inst["anos_experiencia"] for inst in instrumentos),
            }
        )
    return musicos


def _pedido_aleatorio(rng: random.Random, musicos: list) -> ai.Preferencias:
    localizacao = rng.choice([None, rng.choice(ai.DISTRITOS_PT)])
    caracteristicas = rng.sample(CARACTERISTICAS, rng.choice([0, 0, 1, 2]))

    if rng.random() < 0.5:
        # procurar um músico
        return ai.Preferencias(
            instrumento=rng.choice([None, rng.choice(INSTRUMENTOS)]),
            anos_experiencia=rng.choice([None, rng.randint(0, 15)]),
            localizacao=localizacao,
            caracteristicas=caracteristicas,
        )

    # formar uma banda: 2 ou 3 lugares, às vezes com o próprio utilizador (perfil) num lugar
    papeis = [rng.choice(INSTRUMENTOS) for _ in range(rng.randint(2, 3))]
    lugares = [(papel, "livre") for papel in papeis]
    perfil = None
    if rng.random() < 0.5:
        perfil = dict(rng.choice(musicos))
        lugares.insert(0, (perfil["instrumentos"][0]["nome"], ai.TU))
    return ai.Preferencias(
        localizacao=localizacao,
        caracteristicas=caracteristicas,
        instrumentos_requeridos=papeis,
        lugares=lugares,
        perfil=perfil,
        politica_localizacao_banda=rng.choice(["proximos", "todos_igual", "livre"]),
    )


# Substitui CSP.otimizar durante um bloco `with`. Cada otimização corre duas vezes: como o motor a
# faz (com poda) e sem poda nenhuma, o que obriga o backtracking a visitar todas as soluções do CSP.
# Guarda quantas otimizações houve, quantas soluções a enumeração exaustiva visitou e as diferenças.
class VerificarContraEnumeracao:
    def __init__(self) -> None:
        self.otimizacoes = 0
        self.solucoes = 0
        self.diferencas = []

    def __enter__(self):
        original = ai.CSP.otimizar
        self._original = original

        def otimizar(csp, objetivo, k, limite_superior=None, ordenar_valores=None, identificar=None, desempate=None):
            com_poda = original(csp, objetivo, k, limite_superior, ordenar_valores, identificar, desempate)

            visitadas = [0]

            def objetivo_contado(solucao):
                visitadas[0] += 1
                return objetivo(solucao)

            exaustiva = original(csp, objetivo_contado, k, None, ordenar_valores, identificar, desempate)

            chave = identificar or (lambda s: tuple(sorted(s.items(), key=str)))
            a = [(round(valor, 9), chave(s)) for valor, s in com_poda]
            b = [(round(valor, 9), chave(s)) for valor, s in exaustiva]
            self.otimizacoes += 1
            self.solucoes += visitadas[0]
            if a != b:
                self.diferencas.append({"com_poda": a, "exaustiva": b})
            return com_poda

        ai.CSP.otimizar = otimizar
        return self

    def __exit__(self, *exc) -> None:
        ai.CSP.otimizar = self._original


# Conta os nós da árvore de procura (chamadas ao backtracking) durante um bloco `with`.
class ContarNos:
    def __enter__(self):
        self.nos = 0
        self._original = ai.CSP._retroceder
        contador = self

        def retroceder(csp, *args, **kwargs):
            contador.nos += 1
            return contador._original(csp, *args, **kwargs)

        ai.CSP._retroceder = retroceder
        return self

    def __exit__(self, *exc) -> None:
        ai.CSP._retroceder = self._original


# Desliga a poda do branch & bound durante um bloco `with` (o resto do motor fica igual).
class SemPoda:
    def __enter__(self):
        self._original = ai.CSP.otimizar
        original = self._original

        def otimizar(csp, objetivo, k, limite_superior=None, ordenar_valores=None, identificar=None, desempate=None):
            return original(csp, objetivo, k, None, ordenar_valores, identificar, desempate)

        ai.CSP.otimizar = otimizar
        return self

    def __exit__(self, *exc) -> None:
        ai.CSP.otimizar = self._original


def _resumo_bandas(resultados: list) -> list:
    return [(b["score"], tuple(m.get("id") for m in b["membros"])) for b in resultados]


# Pedidos típicos do chat, passados pelo mesmo caminho que o servidor usa (ai.responder).
# O da banda é o mais comum na aplicação: o utilizador (guitarrista em Lisboa) quer formar uma banda,
# o que dá três lugares livres (voz, baixo e bateria).
PERFIL_GUITARRISTA = {
    "id": 0,
    "nome": "Tu",
    "localizacao": "Lisboa",
    "instrumentos": [{"nome": "Guitarrista", "anos_experiencia": 5, "nivel": "avancado"}],
    "caracteristicas": ["Rock", "Pontual"],
}


def _responder(musicos: list, texto: str, perfil=None) -> dict:
    return ai.responder(
        {
            "musicos": musicos,
            "bandas": [],
            "texto": texto,
            "preferencias": {},
            "instrumentos_conhecidos": INSTRUMENTOS,
            "caracteristicas_conhecidas": CARACTERISTICAS,
            "perfil": perfil,
            "max_resultados": 8,
            "max_bandas": 5,
        }
    )


def pedido_banda(musicos: list, perfil: dict = PERFIL_GUITARRISTA) -> dict:
    return _responder(musicos, "quero formar uma banda, sou guitarrista", perfil)


def pedido_musico(musicos: list) -> dict:
    return _responder(musicos, "baterista pontual em Lisboa")


# -------------------------------------------------------------------------------------
# 1. Interpretação de frases
# -------------------------------------------------------------------------------------
# Cada frase traz os campos que um leitor humano tiraria dela. Só se compara o que está indicado.
# Listas: "instrumentos", "proprios" e "ocupados" comparam-se como multiconjuntos; "caracteristicas" como conjunto.
FRASES = [
    ("procuro um vocalista em Coimbra", {"intencao": "musico", "instrumentos": ["Vocalista"], "localizacao": "Coimbra"}),
    ("baterista pontual em Lisboa", {"intencao": "musico", "instrumentos": ["Baterista"], "localizacao": "Lisboa", "caracteristicas": ["Pontual"]}),
    ("guitarrista em lisboa", {"intencao": "musico", "instrumentos": ["Guitarrista"], "localizacao": "Lisboa"}),
    ("preciso de um pianista com 5 anos de experiência", {"intencao": "musico", "instrumentos": ["Pianista"], "anos_experiencia": 5}),
    ("baixista com três anos de experiência no Porto", {"instrumentos": ["Baixista"], "anos_experiencia": 3, "localizacao": "Porto"}),
    ("quero um guitarrista de rock criativo", {"instrumentos": ["Guitarrista"], "caracteristicas": ["Rock", "Criativo"]}),
    ("vocalista em Castelo Branco", {"instrumentos": ["Vocalista"], "localizacao": "Castelo Branco"}),
    ("baterista em Viana do Castelo", {"instrumentos": ["Baterista"], "localizacao": "Viana do Castelo"}),
    ("guitarrista em Evora", {"instrumentos": ["Guitarrista"], "localizacao": "Évora"}),
    ("pianista em Setubal", {"instrumentos": ["Pianista"], "localizacao": "Setúbal"}),
    ("vocalista em Lisbo", {"instrumentos": ["Vocalista"], "localizacao": "Lisboa"}),
    ("guitarista em Braga", {"instrumentos": ["Guitarrista"], "localizacao": "Braga"}),
    ("pianista pontoal", {"instrumentos": ["Pianista"], "caracteristicas": ["Pontual"]}),
    ("dois guitarristas e um baterista", {"intencao": "formar_banda", "instrumentos": ["Guitarrista", "Guitarrista", "Baterista"]}),
    ("quero formar uma banda, sou guitarrista", {"intencao": "formar_banda", "instrumentos": [], "proprios": ["Guitarrista"]}),
    ("já temos baterista", {"instrumentos": [], "ocupados": ["Baterista"]}),
    ("e um pianista", {"instrumentos": ["Pianista"], "aditivo": True}),
    ("quero entrar numa banda de jazz", {"intencao": "integrar_banda", "caracteristicas": ["Jazz"]}),
    ("procuro uma banda em Coimbra", {"intencao": "integrar_banda", "localizacao": "Coimbra"}),
    ("preciso de um baterista para a minha banda", {"intencao": "musico", "instrumentos": ["Baterista"]}),
    ("baixista para a banda", {"intencao": "musico", "instrumentos": ["Baixista"]}),
    ("vocalista com 20 anos de idade", {"instrumentos": ["Vocalista"], "anos_experiencia": None}),
    ("guitarrista com dez anos de experiência", {"instrumentos": ["Guitarrista"], "anos_experiencia": 10}),
    ("não tenho baterista, sou baixista", {"instrumentos": ["Baterista"], "proprios": ["Baixista"]}),
    ("quero montar um grupo com baixista e vocalista", {"intencao": "formar_banda", "instrumentos": ["Baixista", "Vocalista"]}),
    ("três vocalistas", {"intencao": "formar_banda", "instrumentos": ["Vocalista", "Vocalista", "Vocalista"]}),
    ("alguém versátil e organizado em Faro", {"intencao": "musico", "instrumentos": [], "caracteristicas": ["Versátil", "Organizado"], "localizacao": "Faro"}),
    ("músico de pop-rock acústico", {"intencao": "musico", "caracteristicas": ["Pop-Rock", "Acústico"]}),
    ("saxofonista em Aveiro", {"instrumentos": ["Saxofone"], "localizacao": "Aveiro"}),
]

# Falhas conhecidas: (frase, campo) -> motivo. Uma falha que não esteja aqui faz o teste falhar.
FALHAS_CONHECIDAS = {
    ("pianista pontoal", "caracteristicas"): (
        "«pontoal» tem semelhança {:.3f} com «pontual», abaixo do limiar de 0,86 das características".format(
            ai._safe_ratio("pontoal", "pontual")
        )
    ),
}


def _igual(campo: str, obtido, esperado) -> bool:
    if campo == "caracteristicas":
        return set(obtido or []) == set(esperado)
    if campo in ("instrumentos", "proprios", "ocupados"):
        return sorted(obtido or []) == sorted(esperado)
    return obtido == esperado


class TestInterpretacaoDeFrases(unittest.TestCase):
    def test_frases(self):
        falhas = {}
        frases_certas = 0
        campos_certos = 0
        campos_total = 0
        for frase, esperado in FRASES:
            obtido = ai.interpretar_texto(frase, INSTRUMENTOS, CARACTERISTICAS)
            frase_certa = True
            for campo, valor in esperado.items():
                campos_total += 1
                if _igual(campo, obtido.get(campo), valor):
                    campos_certos += 1
                else:
                    frase_certa = False
                    falhas[(frase, campo)] = (valor, obtido.get(campo))
            frases_certas += frase_certa

        print(f"\n  Interpretação: {frases_certas}/{len(FRASES)} frases e {campos_certos}/{campos_total} campos "
              f"({100 * campos_certos / campos_total:.1f} %)")
        for (frase, campo), (esperado, obtido) in falhas.items():
            motivo = FALHAS_CONHECIDAS.get((frase, campo), "FALHA NOVA")
            print(f"    «{frase}» [{campo}]: esperado {esperado!r}, obtido {obtido!r} -> {motivo}")

        novas = sorted(set(falhas) - set(FALHAS_CONHECIDAS))
        self.assertEqual(novas, [], "Há frases mal interpretadas que não são falhas conhecidas")
        corrigidas = sorted(set(FALHAS_CONHECIDAS) - set(falhas))
        self.assertEqual(corrigidas, [], "Uma falha conhecida já passa: retira-a de FALHAS_CONHECIDAS")


# -------------------------------------------------------------------------------------
# 2. Otimização vs. enumeração exaustiva
# -------------------------------------------------------------------------------------
class TestOtimizacaoVsEnumeracao(unittest.TestCase):
    CENARIOS = 150
    SEMENTE = 2026

    def test_cenarios_aleatorios(self):
        rng = random.Random(self.SEMENTE)
        tamanhos = []
        with VerificarContraEnumeracao() as verificacao:
            for _ in range(self.CENARIOS):
                musicos = _musicos_aleatorios(rng, rng.randint(15, 40))
                tamanhos.append(len(musicos))
                prefs = _pedido_aleatorio(rng, musicos)
                ai.CSPMatcherFacade(musicos).resolver(prefs, max_resultados=5)

        print(f"\n  {self.CENARIOS} cenários ({min(tamanhos)} a {max(tamanhos)} músicos): "
              f"{verificacao.otimizacoes} otimizações, {verificacao.solucoes} soluções na enumeração exaustiva, "
              f"{len(verificacao.diferencas)} diferenças")
        self.assertGreater(verificacao.otimizacoes, 0)
        self.assertEqual(verificacao.diferencas, [], "A otimização com poda deu um resultado diferente da enumeração")


# -------------------------------------------------------------------------------------
# 3. Poda: nós visitados e tempo, com e sem poda
# -------------------------------------------------------------------------------------
# Dois casos do mesmo pedido de três lugares:
#   - perfil com distrito: o motor exige esse distrito, por isso sobram poucos candidatos (caso típico)
#   - perfil sem distrito: todos os músicos do instrumento são candidatos (procura grande)
class TestPoda(unittest.TestCase):
    CASOS = (
        ("perfil em Lisboa", PERFIL_GUITARRISTA),
        ("perfil sem distrito", {**PERFIL_GUITARRISTA, "localizacao": None}),
    )

    def test_banda_de_tres_lugares_com_150_musicos(self):
        musicos = _musicos_aleatorios(random.Random(7), 150)

        def correr(perfil):
            with ContarNos() as contagem:
                inicio = time.perf_counter()
                resposta = pedido_banda(musicos, perfil)
                ms = (time.perf_counter() - inicio) * 1000
            return resposta["resultados"], contagem.nos, ms

        print()
        for nome, perfil in self.CASOS:
            with self.subTest(nome):
                com_poda, nos_com, ms_com = correr(perfil)
                with SemPoda():
                    sem_poda, nos_sem, ms_sem = correr(perfil)

                lugares = sum(1 for m in com_poda[0]["membros"] if not m.get("tu") and not m.get("ocupado"))
                print(f"  Banda de {lugares} lugares, 150 músicos, {nome}: nós {nos_sem} -> {nos_com} "
                      f"({100 * (nos_com - nos_sem) / nos_sem:+.1f} %), tempo {ms_sem:.0f} ms -> {ms_com:.0f} ms")
                self.assertEqual(lugares, 3)
                self.assertEqual(_resumo_bandas(com_poda), _resumo_bandas(sem_poda), "A poda mudou o resultado")
                self.assertLess(nos_com, nos_sem)


# -------------------------------------------------------------------------------------
# 4. Escala: tempo do motor (sem o arranque do Python) de 100 a 2000 músicos
# -------------------------------------------------------------------------------------
class TestEscala(unittest.TestCase):
    TAMANHOS = (100, 250, 500, 1000, 2000)
    REPETICOES = 3

    def test_tempo_do_motor(self):
        def mediana_ms(musicos, pedido):
            tempos = []
            for _ in range(self.REPETICOES):
                inicio = time.perf_counter()
                resposta = pedido(musicos)
                tempos.append((time.perf_counter() - inicio) * 1000)
                self.assertTrue(resposta["resultados"])
            return statistics.median(tempos)

        print("\n  Músicos | músico (ms) | banda (ms)")
        for n in self.TAMANHOS:
            musicos = _musicos_aleatorios(random.Random(n), n)
            print(f"  {n:7d} | {mediana_ms(musicos, pedido_musico):11.1f} | {mediana_ms(musicos, pedido_banda):10.1f}")


if __name__ == "__main__":
    unittest.main(verbosity=2)
