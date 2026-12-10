// Testes de integração do Circle AI: pedidos HTTP a POST /ai/chat num servidor real.
//
// Cada execução arranca o backend (node src/server.js) numa porta livre, ligado ao MySQL com a base de
// dados de demonstração (db/soundcircle.sql), e no fim desliga-o. Não mexe no servidor do nodemon.
//
//   Tabela 1                    -> os cenários principais do relatório
//   Resposta ideal conhecida    -> pedidos em que se sabe, a partir dos dados, qual deve ser o 1.º resultado e o rótulo
//   Desempenho                  -> latência de 40 pedidos de cada tipo e o peso do arranque do Python
//   Falhas conhecidas           -> marcadas como TODO: correm e mostram o erro, mas não fazem falhar a execução
//
// Como correr (a partir de backend/, com o MySQL ligado):
//   node --test tests/integracao.test.js
const { describe, test, before, after } = require('node:test');
const assert = require('node:assert/strict');
const { spawn, execFileSync } = require('node:child_process');
const fs = require('node:fs');
const net = require('node:net');
const path = require('node:path');

const BACKEND = path.resolve(__dirname, '..');
const PYTHON_BIN = process.env.PYTHON_BIN || 'python3';

// ---------------------------------------------------------------------------------------------
// Utilitários
// ---------------------------------------------------------------------------------------------
const portaLivre = () =>
  new Promise((resolve, reject) => {
    const srv = net.createServer();
    srv.on('error', reject);
    srv.listen(0, () => {
      const { port } = srv.address();
      srv.close(() => resolve(port));
    });
  });

// Arranca o backend como processo filho e espera pela linha do servidor e pela da base de dados.
async function arrancarServidor(envExtra = {}) {
  const porta = await portaLivre();
  const child = spawn(process.execPath, ['src/server.js'], {
    cwd: BACKEND,
    env: { ...process.env, PORT: String(porta), ...envExtra },
    stdio: ['ignore', 'pipe', 'pipe'],
  });
  let log = '';
  await new Promise((resolve, reject) => {
    const limite = setTimeout(() => reject(new Error(`O servidor não arrancou em 15 s:\n${log}`)), 15000);
    const ler = (dados) => {
      log += dados;
      if (/Servidor a correr/.test(log) && /Ligado à base de dados|Erro ao ligar à base de dados/.test(log)) {
        clearTimeout(limite);
        resolve();
      }
    };
    child.stdout.on('data', ler);
    child.stderr.on('data', ler);
    child.on('exit', (codigo) => {
      clearTimeout(limite);
      reject(new Error(`O servidor terminou ao arrancar (código ${codigo}):\n${log}`));
    });
  });
  return {
    url: `http://localhost:${porta}`,
    child,
    log: () => log,
    vivo: () => child.exitCode === null && child.signalCode === null,
    parar: () => {
      if (child.exitCode === null && child.signalCode === null) child.kill();
    },
  };
}

async function chat(url, corpo) {
  const resposta = await fetch(`${url}/ai/chat`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(corpo),
  });
  return { status: resposta.status, corpo: await resposta.json() };
}

// O mesmo rótulo que a página mostra (frontend/src/pages/ai.jsx).
const rotulo = (r) => (r.exato ? 'exato' : r.proximo === false ? 'outra opção' : 'semelhante');

// Resultados de uma resposta, seja de músicos ou de bandas.
const resultados = (corpo) => corpo.matches || corpo.bandas || [];

const mediana = (xs) => {
  const s = [...xs].sort((a, b) => a - b);
  const m = Math.floor(s.length / 2);
  return s.length % 2 ? s[m] : (s[m - 1] + s[m]) / 2;
};
const percentil = (xs, p) => {
  const s = [...xs].sort((a, b) => a - b);
  return s[Math.min(s.length - 1, Math.ceil((p / 100) * s.length) - 1)];
};
const ms = (inicio) => Number(process.hrtime.bigint() - inicio) / 1e6;

// ---------------------------------------------------------------------------------------------
// Servidor partilhado pelos testes
// ---------------------------------------------------------------------------------------------
let servidor;

before(async () => {
  servidor = await arrancarServidor();
  assert.match(
    servidor.log(),
    /Ligado à base de dados/,
    'O backend não se ligou ao MySQL. Verifica se o MySQL está a correr.'
  );

  // Confirma que a base de dados ligada é a de demonstração: são estes os dados de que os testes dependem.
  const instrumentos = await (await fetch(`${servidor.url}/instrumentos`)).json();
  const userInst = await (await fetch(`${servidor.url}/user_inst`)).json();
  assert.deepEqual(
    instrumentos.map((i) => i.nome).sort(),
    ['Baixista', 'Baterista', 'Guitarrista', 'Pianista', 'Vocalista'],
    'A base de dados não é a de demonstração: importa db/soundcircle.sql'
  );
  assert.equal(userInst.length, 13, 'A base de dados não é a de demonstração: importa db/soundcircle.sql');
});

after(() => servidor?.parar());

// ---------------------------------------------------------------------------------------------
// Tabela 1: cenários principais
// ---------------------------------------------------------------------------------------------
describe('Tabela 1: cenários principais', () => {
  test('«vocalista em Coimbra» -> Ines Pinho, exata', async () => {
    const { status, corpo } = await chat(servidor.url, { texto: 'vocalista em Coimbra' });
    assert.equal(status, 200);
    assert.equal(corpo.modo, 'musico');
    assert.equal(corpo.matches[0].nome, 'Ines Pinho');
    assert.equal(rotulo(corpo.matches[0]), 'exato');
    assert.equal(corpo.exactCount, 1);
  });

  test('«baterista pontual em Lisboa» -> A. Caeiro (9,5), T. Rodrigues (6,5), J. Mendes (4,4)', async (t) => {
    const { status, corpo } = await chat(servidor.url, { texto: 'baterista pontual em Lisboa' });
    assert.equal(status, 200);
    assert.deepEqual(
      corpo.matches.map((m) => [m.nome, Number(m.score.toFixed(1))]),
      [
        ['Alberto Caeiro', 9.5],
        ['Tomas Rodrigues', 6.5],
        ['José Mendes', 4.4],
      ]
    );
    // nenhum baterista cumpre tudo: a API conta-os em similarCount e a página mostra "outra opção"
    assert.equal(corpo.exactCount, 0);
    assert.equal(corpo.similarCount, 3);
    assert.ok(corpo.matches.every((m) => rotulo(m) === 'outra opção'));

    // pontuação do Alberto Caeiro: 4 × instrumento + 2,5 × localização + 3,5 × características + 0,5 (3 critérios)
    const d = corpo.matches[0].detalhes;
    assert.deepEqual([d.instrumento, d.localizacao, d.caracteristicas], [1, 0.6, 1]);
    const formula = 4 * d.instrumento + 2.5 * d.localizacao + 3.5 * d.caracteristicas + 0.5;
    assert.equal(formula, 9.5);
    assert.equal(d.score_total, 9.5);
    const pt = (x) => String(x).replace('.', ',');
    t.diagnostic(
      `Alberto Caeiro: 4 × ${pt(d.instrumento)} + 2,5 × ${pt(d.localizacao)} + 3,5 × ${pt(d.caracteristicas)} + 0,5 = ${pt(formula)}`
    );
  });

  test('«guitarrista em lisboa» -> Miguel Dias e Matilde Campos, exatos', async () => {
    const { status, corpo } = await chat(servidor.url, { texto: 'guitarrista em lisboa' });
    assert.equal(status, 200);
    assert.deepEqual(corpo.matches.map((m) => m.nome).sort(), ['Matilde Campos', 'Miguel Dias']);
    assert.ok(corpo.matches.every((m) => rotulo(m) === 'exato'));
  });

  test('pedido vazio -> erro 400', async () => {
    const { status, corpo } = await chat(servidor.url, { texto: '   ' });
    assert.equal(status, 400);
    assert.ok(corpo.error);
  });

  test('«banda de rock» -> Queen', async () => {
    const { status, corpo } = await chat(servidor.url, { texto: 'banda de rock' });
    assert.equal(status, 200);
    assert.equal(corpo.modo, 'bandas_existentes');
    assert.equal(corpo.bandas[0].nome, 'Queen');
    assert.equal(rotulo(corpo.bandas[0]), 'exato');
  });

  test('conversa «formar banda, sou guitarrista» / «já temos baterista» / «e um pianista»', async (t) => {
    let contexto = null;
    let corpo;
    for (const texto of ['quero formar uma banda, sou guitarrista', 'já temos baterista', 'e um pianista']) {
      ({ corpo } = await chat(servidor.url, { texto, contexto }));
      assert.equal(corpo.modo, 'formar_banda', `«${texto}» devia continuar a formar a banda`);
      contexto = corpo.contexto;
    }
    const lugares = corpo.preferenciasEfetivas.lugares;
    const porTipo = (tipo) => lugares.filter((l) => l.tipo === tipo).map((l) => l.papel).sort();
    assert.deepEqual(porTipo('livre'), ['Baixista', 'Pianista', 'Vocalista']);
    assert.deepEqual(porTipo('ocupado'), ['Baterista']);
    assert.deepEqual(porTipo('tu'), ['Guitarrista']);
    assert.ok(corpo.bandas.length > 0, 'devia propor pelo menos uma banda');
    t.diagnostic(`lugares: ${lugares.map((l) => `${l.papel} (${l.tipo})`).join(', ')}`);
  });

  test('«dois pianistas e um baterista» -> só há 1 pianista disponível', async () => {
    const { status, corpo } = await chat(servidor.url, { texto: 'dois pianistas e um baterista' });
    assert.equal(status, 200);
    assert.equal(corpo.modo, 'formar_banda');
    assert.deepEqual(corpo.bandas, []);
    assert.deepEqual(corpo.faltas, [{ instrumento: 'Pianista', pedidos: 2, disponiveis: 1 }]);
  });

  test('20 pedidos em paralelo -> 20 respostas iguais às sequenciais', async (t) => {
    const textos = ['vocalista em Coimbra', 'baterista pontual em Lisboa', 'banda de rock', 'quero formar uma banda, sou guitarrista'];
    const esperado = {};
    for (const texto of textos) esperado[texto] = (await chat(servidor.url, { texto })).corpo;

    const pedidos = Array.from({ length: 20 }, (_, i) => textos[i % textos.length]);
    const inicio = process.hrtime.bigint();
    const respostas = await Promise.all(pedidos.map((texto) => chat(servidor.url, { texto })));
    const total = ms(inicio);

    respostas.forEach((r, i) => {
      assert.equal(r.status, 200);
      assert.deepEqual(r.corpo, esperado[pedidos[i]]);
    });
    t.diagnostic(`20 respostas em ${total.toFixed(0)} ms`);
  });
});

// ---------------------------------------------------------------------------------------------
// Pedidos com resposta ideal conhecida
// ---------------------------------------------------------------------------------------------
// A resposta ideal foi tirada à mão dos dados de demonstração (db/soundcircle.sql), sem correr o motor.
const RESPOSTAS_IDEAIS = [
  ['vocalista em Coimbra', ['Ines Pinho'], 'exato'], // a única vocalista de Coimbra
  ['baterista pontual em Lisboa', ['Alberto Caeiro'], 'outra opção'], // único baterista pontual, mas em Castelo Branco
  ['guitarrista em lisboa', ['Miguel Dias', 'Matilde Campos'], 'exato'], // os dois guitarristas, ambos em Lisboa
  ['banda de rock', ['Queen'], 'exato'], // a única banda com Rock
  ['pianista', ['Tiago Morais'], 'exato'], // o único pianista
  ['baterista na Guarda', ['José Mendes'], 'exato'], // o único baterista da Guarda
  ['vocalista com 7 anos de experiência', ['Mariana Leitão'], 'exato'], // a única vocalista com 7 anos
  ['baixista pontual', ['Jorge Ferreira'], 'exato'], // dos dois baixistas, só ele é pontual
  ['quero entrar numa banda em Coimbra', ['Quatro e Meia'], 'exato'], // a única banda de Coimbra
  ['vocalista em Leiria', ['Ines Pinho'], 'semelhante'], // ninguém em Leiria; Coimbra faz fronteira
  ['baterista com 4 anos em Lisboa', ['Tomas Rodrigues'], 'exato'], // o único baterista de Lisboa, com 4 anos
];

describe('Pedidos com resposta ideal conhecida: 1.º resultado e rótulo', () => {
  for (const [texto, primeiros, rotuloEsperado] of RESPOSTAS_IDEAIS) {
    test(`«${texto}» -> ${primeiros.join(' ou ')} (${rotuloEsperado})`, async () => {
      const { status, corpo } = await chat(servidor.url, { texto });
      assert.equal(status, 200);
      const primeiro = resultados(corpo)[0];
      assert.ok(primeiro, 'sem resultados');
      assert.ok(primeiros.includes(primeiro.nome), `1.º resultado: ${primeiro.nome}`);
      assert.equal(rotulo(primeiro), rotuloEsperado);
    });
  }
});

// ---------------------------------------------------------------------------------------------
// Desempenho (os tempos dependem da máquina: só se mostram, não se exigem)
// ---------------------------------------------------------------------------------------------
describe('Desempenho', () => {
  const N = 40;
  const TIPOS = [
    ['procurar músico', 'baterista pontual em Lisboa'],
    ['formar banda', 'quero formar uma banda, sou guitarrista'],
    ['integrar banda', 'quero entrar numa banda de rock'],
  ];
  const medianas = [];

  for (const [tipo, texto] of TIPOS) {
    test(`latência de ${N} pedidos: ${tipo}`, async (t) => {
      const tempos = [];
      for (let i = 0; i < N; i += 1) {
        const inicio = process.hrtime.bigint();
        const { status } = await chat(servidor.url, { texto });
        tempos.push(ms(inicio));
        assert.equal(status, 200);
      }
      medianas.push(mediana(tempos));
      t.diagnostic(`mediana ${mediana(tempos).toFixed(0)} ms, percentil 95 ${percentil(tempos, 95).toFixed(0)} ms`);
    });
  }

  test(`arranque do Python (${N} execuções do ai.py sem músicos)`, async (t) => {
    const script = path.join(BACKEND, 'ai', 'ai.py');
    const tempos = [];
    for (let i = 0; i < N; i += 1) {
      const inicio = process.hrtime.bigint();
      await new Promise((resolve, reject) => {
        const child = spawn(PYTHON_BIN, [script]);
        child.on('error', reject);
        child.stdout.resume();
        child.on('close', (codigo) => (codigo === 0 ? resolve() : reject(new Error(`ai.py saiu com ${codigo}`))));
        child.stdin.end(JSON.stringify({ musicos: [] }));
      });
      tempos.push(ms(inicio));
    }
    const arranque = mediana(tempos);
    const totalMediano = mediana(medianas);
    t.diagnostic(
      `arranque: mediana ${arranque.toFixed(0)} ms` +
        (medianas.length ? ` (${((100 * arranque) / totalMediano).toFixed(0)} % da latência mediana)` : '')
    );
  });
});

// ---------------------------------------------------------------------------------------------
// Falhas conhecidas (TODO): o teste descreve o comportamento correto, que ainda não acontece
// ---------------------------------------------------------------------------------------------
describe('Falhas conhecidas', () => {
  test(
    'Python indisponível -> o servidor responde 500 e continua a correr',
    { todo: 'o erro do processo filho não é tratado em aiController.js e o servidor termina' },
    async (t) => {
      const semPython = await arrancarServidor({ PYTHON_BIN: '/caminho/inexistente/python3' });
      try {
        let status;
        try {
          status = (await chat(semPython.url, { texto: 'vocalista em Coimbra' })).status;
        } catch (err) {
          status = `sem resposta (${err.cause?.code || err.message})`;
        }
        await new Promise((r) => setTimeout(r, 300));
        t.diagnostic(`resposta: ${status}; servidor ${semPython.vivo() ? 'continua a correr' : 'terminou'}`);
        assert.equal(status, 500);
        assert.ok(semPython.vivo(), 'o servidor terminou');
      } finally {
        semPython.parar();
      }
    }
  );

  // Em Linux os nomes de ficheiros distinguem maiúsculas. Um clone recebe os nomes que estão no git,
  // por isso cada require tem de bater exatamente com um ficheiro do `git ls-files`.
  test(
    'Arranque em Linux -> todos os require batem com os nomes dos ficheiros no git',
    { todo: 'há importações que só diferem do ficheiro nas maiúsculas (funciona no macOS, falha em Linux)' },
    (t) => {
      const noGit = new Set(
        execFileSync('git', ['ls-files', 'src'], { cwd: BACKEND, encoding: 'utf8' }).split('\n').filter(Boolean)
      );
      const falhas = new Map();
      for (const ficheiro of noGit) {
        if (!ficheiro.endsWith('.js')) continue;
        const codigo = fs.readFileSync(path.join(BACKEND, ficheiro), 'utf8');
        for (const [, caminho] of codigo.matchAll(/require\(\s*['"](\.{1,2}\/[^'"]+)['"]\s*\)/g)) {
          const alvo = path.posix.normalize(path.posix.join(path.posix.dirname(ficheiro), caminho));
          const encontrado = [alvo, `${alvo}.js`, `${alvo}.json`, `${alvo}/index.js`].some((c) => noGit.has(c));
          if (!encontrado) {
            const real = [...noGit].find((c) => c.toLowerCase() === `${alvo}.js`.toLowerCase());
            falhas.set(alvo, `require('${alvo}') mas no git está ${real || '(nada)'}`);
          }
        }
      }
      for (const falha of falhas.values()) t.diagnostic(falha);
      assert.equal(falhas.size, 0, `${falhas.size} importações não batem com o git`);
    }
  );
});
