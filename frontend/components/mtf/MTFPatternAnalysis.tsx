"use client";
import { useEffect, useState, type ReactNode } from "react";
import { createPortal } from "react-dom";
import { oneHourOutcome } from "@/lib/mtfStudyHorizon";
import type { MTFConfig } from "./types";
function ReadingSlot({target,children}:{target?:HTMLElement|null;children:ReactNode}) {return target?createPortal(children,target):children;}
import { apiFetch } from "@/lib/api";
import {
  compatibleSnapshot,
  currentProbability,
  formationLabels,
  studyStates,
  studyReason,
  type PatternSnapshot,
  type PatternOverlay,
  type StudyConfig,
  type StudyCandle,
} from "@/lib/mtfPatterns";

const endpoint = "/mtf/pattern-analysis";
type Bootstrap = {
  config: StudyConfig | null;
  preset: StudyConfig;
  schema: Record<string, unknown>;
  capabilities: { ready: boolean; reason: string | null };
};
type Job = {
  id: string;
  status: string;
  error?: string;
  result?:
    PatternSnapshot | { status: string; report: Record<string, unknown> };
};
type Matches = {
  current_window: StudyCandle[];
  items: {
    start: number;
    end: number;
    distance: number;
    contributions: Record<string, number>;
    candles: StudyCandle[];
    continuation: StudyCandle[];
    outcome: { state: string; success: number | null };
  }[];
  next_offset: number | null;
  total: number;
};
const pct = (v: number | null | undefined) =>
  v == null
    ? "—"
    : `${(v * 100).toLocaleString("pt-BR", { maximumFractionDigits: 1 })}%`;
const date = (t: number) => new Date(t * 1000).toLocaleString("pt-BR");
function Trace({
  current,
  match,
  continuation,
}: {
  current: StudyCandle[];
  match: StudyCandle[];
  continuation: StudyCandle[];
}) {
  const normalize = (rows: StudyCandle[], ref: number) =>
    rows.map((c) => c.close / ref - 1);
  if (!current.length || !match.length) return null;
  const a = normalize(current, current[0].close),
    b = normalize([...match, ...continuation], match[0].close);
  const low = Math.min(...a, ...b),
    high = Math.max(...a, ...b),
    span = high - low || 1,
    width = Math.max(a.length, b.length) - 1 || 1;
  const path = (values: number[], offset = 0) =>
    values
      .map(
        (v, i) =>
          `${((i + offset) * 380) / width + 10},${110 - ((v - low) * 100) / span}`,
      )
      .join(" ");
  return (
    <svg
      viewBox="0 0 400 130"
      role="img"
      aria-label="Comparação normalizada: atual em azul, histórico em cinza e continuação pontilhada"
    >
      <polyline points={path(a)} fill="none" stroke="#22d3ee" strokeWidth="2" />
      <polyline
        points={path(b.slice(0, match.length))}
        fill="none"
        stroke="#94a3b8"
        strokeWidth="2"
      />
      <polyline
        points={path(b.slice(match.length - 1), match.length - 1)}
        fill="none"
        stroke="#94a3b8"
        strokeWidth="2"
        strokeDasharray="4 4"
      />
      <line
        x1={((match.length - 1) * 380) / width + 10}
        x2={((match.length - 1) * 380) / width + 10}
        y1="5"
        y2="120"
        stroke="currentColor"
        strokeDasharray="2 4"
      />
    </svg>
  );
}
export default function MTFPatternAnalysis({
  symbol,
  timeframe,
  watchlist,
  closedAt,
  asOf,
  now = Date.now,
  summaryTarget,
  strategySizing,
  onOverlay,
}: {
  symbol: string;
  timeframe: string;
  watchlist: string;
  closedAt: number | null;
  asOf?: number;
  now?: () => number;
  summaryTarget?: HTMLElement|null;
  strategySizing?: MTFConfig["stop_sizing"];
  onOverlay: (overlay: PatternOverlay | null) => void;
}) {
  const [boot, setBoot] = useState<Bootstrap | null>(null),
    [draft, setDraft] = useState(""),
    [editing, setEditing] = useState(false),
    [validated, setValidated] = useState<string | null>(null);
  const [revision, setRevision] = useState(0),
    [request, setRequest] = useState(0),
    [calibrateFor, setCalibrateFor] = useState("");
  const selection = `${symbol}:${timeframe}:${watchlist}:${closedAt}`;
  const kind = calibrateFor === selection ? "CALIBRATE" : "ANALYZE";
  const [snapshot, setSnapshot] = useState<PatternSnapshot | null>(null),
    [status, setStatus] = useState(""),
    [error, setError] = useState(""),
    [selected, setSelected] = useState(""),
    [report, setReport] = useState<unknown>(null),
    [busy, setBusy] = useState(false);
  const [matches, setMatches] = useState<Matches | null>(null),
    [matchOpen, setMatchOpen] = useState(false),
    [matchError, setMatchError] = useState(""),
    [offset, setOffset] = useState(0),
    [clock, setClock] = useState(() => now() / 1000);
  useEffect(() => {
    const c = new AbortController();
    apiFetch<Bootstrap>(`${endpoint}/bootstrap`, { signal: c.signal })
      .then((b) => {
        if (c.signal.aborted) return;
        setBoot(b);
        setDraft(JSON.stringify(b.config ?? b.preset, null, 2));
      })
      .catch((e) => {
        if (!c.signal.aborted) setError(e.message);
      });
    return () => c.abort();
  }, [revision]);
  const cfg = boot?.config;
  const [historyCoverage,setHistoryCoverage]=useState<{timeframe:string;accepted:number;expected:number;gaps:number;status:string;ingested_at:number}[]|null>(null);
  useEffect(()=>{const controller=new AbortController();setHistoryCoverage(null);apiFetch<{frames:NonNullable<typeof historyCoverage>}>(`${endpoint}/history?symbol=${encodeURIComponent(symbol)}`,{signal:controller.signal}).then(v=>{if(!controller.signal.aborted)setHistoryCoverage(v.frames);}).catch(()=>{if(!controller.signal.aborted)setHistoryCoverage(null);});return()=>controller.abort();},[symbol,revision,request]);
  useEffect(() => {
    const c = new AbortController();
    let timer: ReturnType<typeof setTimeout> | undefined;
    setSnapshot(null);
    setReport(null);
    setError("");
    setStatus("");
    setSelected("");
    setMatches(null);
    setMatchOpen(false);
    setOffset(0);
    if (
      !boot?.capabilities.ready ||
      !cfg?.enabled ||
      !cfg.timeframes[timeframe] ||
      !symbol ||
      !watchlist ||
      closedAt == null
    )
      return () => c.abort();
    // Requests are deduplicated on the server; no polling exists with the panel unmounted.
    const deadline =
      Date.now() + cfg.processing.request_deadline_seconds * 1000;
    async function receive(job: Job) {
      if (c.signal.aborted) return;
      setStatus(job.status);
      if (job.status === "COMPLETE" && job.result) {
        if ("identity" in job.result) {
          if (!compatibleSnapshot(job.result, symbol, timeframe)) {
            setError("Resposta de outra seleção descartada.");
            return;
          }
          setSnapshot(job.result);
          setSelected(job.result.formations[0]?.id ?? "");
        } else setReport(job.result);
        return;
      }
      if (["UNAVAILABLE", "CANCELLED"].includes(job.status)) {
        setError(job.error ? studyReason(job.error) : "Pesquisa indisponível.");
        return;
      }
      if (Date.now() >= deadline) {
        setStatus("");
        setError(
          "A pesquisa continua pendente. O gráfico segue disponível; consulte novamente para acompanhar.",
        );
        return;
      }
      timer = setTimeout(() => {
        apiFetch<Job>(`${endpoint}/requests/${job.id}`, { signal: c.signal })
          .then(receive)
          .catch(fail);
      }, cfg!.processing.poll_seconds * 1000);
    }
    function fail(e: Error) {
      if (!c.signal.aborted) setError(e.message);
    }
    setStatus("PENDING");
    apiFetch<Job>(`${endpoint}/requests`, {
      method: "POST",
      signal: c.signal,
      body: JSON.stringify({
        symbol,
        timeframe,
        watchlist_id: watchlist,
        kind,
        ...(asOf ? { as_of: asOf } : {}),
      }),
    })
      .then(receive)
      .catch(fail);
    return () => {
      c.abort();
      if (timer) clearTimeout(timer);
    };
  }, [boot, cfg, symbol, timeframe, watchlist, closedAt, asOf, request, kind]);
  useEffect(() => {
    setClock(now() / 1000);
    if (snapshot?.freshness.valid_until == null) return;
    const wait = snapshot.freshness.valid_until * 1000 - now();
    if (wait <= 0) return;
    const timer = setTimeout(() => setClock(now() / 1000), wait + 1);
    return () => clearTimeout(timer);
  }, [snapshot, now]);
  const fresh =
    !!snapshot &&
    snapshot.freshness.valid_until != null &&
    clock < snapshot.freshness.valid_until;
  useEffect(() => {
    const formation = snapshot?.formations.find((f) => f.id === selected);
    onOverlay(
      formation &&
        fresh &&
        formation.coverage !== "GAP" &&
        !["EXPIRED", "INVALIDATED"].includes(formation.state)
        ? {
            symbol,
            timeframe,
            formation,
            validUntil: snapshot!.freshness.valid_until!,
          }
        : null,
    );
    return () => onOverlay(null);
  }, [snapshot, selected, fresh, symbol, timeframe, onOverlay]);
  useEffect(() => {
    if (!matchOpen || !snapshot) return;
    const c = new AbortController();
    setMatchError("");
    apiFetch<Matches>(
      `${endpoint}/snapshots/${snapshot.snapshot_id}/matches?offset=${offset}`,
      { signal: c.signal },
    )
      .then((v) => {
        if (!c.signal.aborted) setMatches(v);
      })
      .catch((e) => {
        if (!c.signal.aborted) setMatchError(e.message);
      });
    return () => c.abort();
  }, [matchOpen, snapshot, offset]);
  async function validate() {
    setBusy(true);
    setError("");
    try {
      await apiFetch(`${endpoint}/config/validate`, {
        method: "POST",
        body: JSON.stringify(JSON.parse(draft)),
      });
      setValidated(draft);
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setBusy(false);
    }
  }
  async function save() {
    if (validated !== draft) return;
    setBusy(true);
    try {
      await apiFetch(`${endpoint}/config`, { method: "PUT", body: draft });
      setEditing(false);
      setValidated(null);
      setRevision((r) => r + 1);
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setBusy(false);
    }
  }
  const parsedDraft = (() => {
    try {
      const v = JSON.parse(draft);
      return v &&
        typeof v.enabled === "boolean" &&
        Array.isArray(v.detector?.families)
        ? (v as StudyConfig)
        : null;
    } catch {
      return null;
    }
  })();
  function editField(change: Partial<StudyConfig>) {
    if (parsedDraft) {
      setDraft(JSON.stringify({ ...parsedDraft, ...change }, null, 2));
      setValidated(null);
    }
  }
  const [outcomeDraft, setOutcomeDraft] = useState({
    target_pct: "",
    stop_pct: "",
    horizon_candles: "",
  });
  function setOutcome() {
    const value = {
      target_pct: Number(outcomeDraft.target_pct),
      stop_pct: Number(outcomeDraft.stop_pct),
      horizon_candles: Number(outcomeDraft.horizon_candles),
    };
    if (Object.values(value).every((v) => v > 0)) editField({ outcome: value });
  }
  const probability = snapshot ? currentProbability(snapshot, clock) : null;
  const active = snapshot?.formations.find((f) => f.id === selected);
  return (
    <section
      className="mtf-pattern-study"
      aria-label="Pesquisa de formações gráficas"
    >
      <header>
        <div>
          <strong>Formações gráficas e evidência histórica</strong>
          <small>
            Observacional · candles fechados · sem execução de ordens
          </small>
        </div>
        <button onClick={() => setEditing((v) => !v)}>Configurar estudo</button>
      </header>
      {!boot && !error && (
        <p role="status">Carregando configuração da pesquisa…</p>
      )}
      {boot && !boot.capabilities.ready && (
        <p>
          {studyReason(boot.capabilities.reason ?? "RESEARCH_SERVICE_DISABLED")}
        </p>
      )}
      {boot && !cfg?.enabled && (
        <p>Estudo desativado. Revise a configuração para habilitar.</p>
      )}
      {cfg?.enabled && !cfg.timeframes[timeframe] && (
        <p>Timeframe não incluído neste estudo.</p>
      )}
      {error && (
        <p className="mtf-error" role="alert">
          {error}
        </p>
      )}
      {cfg?.enabled && (!cfg.outcome || !cfg.validation) && <p className="mtf-warning">Probabilidade indisponível: {!cfg.outcome?'falta definir o alvo, o stop e o horizonte. ':''}{!cfg.validation?'Falta definir a política de aprovação da calibração. Nenhum critério é preenchido automaticamente.':''}</p>}
      {editing && (
        <div className="mtf-pattern-editor">
          <p>
            Configuração independente da operação. Informe alvo (%), stop (%) e
            horizonte (candles) em <code>outcome</code> para estudar desfechos.
            A política de aprovação em <code>validation</code> deve ser definida
            antes de calibrar; sem ela, não há percentual.
          </p>
          {parsedDraft && (
            <>
              <label>
                <input
                  type="checkbox"
                  checked={parsedDraft.enabled}
                  onChange={(e) => editField({ enabled: e.target.checked })}
                />{" "}
                Habilitar estudo observacional
              </label>
              <fieldset>
                <legend>Contrato do estudo de preço</legend>
                <button disabled={!oneHourOutcome(strategySizing,timeframe)} onClick={()=>{const outcome=oneHourOutcome(strategySizing,timeframe);if(outcome)editField({outcome});}}>Copiar alvo e stop da estratégia · horizonte de uma hora</button>
                <small>{oneHourOutcome(strategySizing,timeframe)?'Cria uma cópia independente. Alterações futuras da estratégia exigem nova revisão e calibração.':'O dimensionamento da estratégia precisa estar ativo, e o período deve dividir exatamente uma hora.'}</small>
                {(
                  [
                    ["target_pct", "Alvo (%)"],
                    ["stop_pct", "Stop (%)"],
                    ["horizon_candles", "Horizonte (candles)"],
                  ] as const
                ).map(([key, label]) => (
                  <label key={key}>
                    {label}
                    <input
                      type="number"
                      min="0"
                      step={key === "horizon_candles" ? "1" : "any"}
                      value={outcomeDraft[key]}
                      onChange={(e) =>
                        setOutcomeDraft((v) => ({
                          ...v,
                          [key]: e.target.value,
                        }))
                      }
                    />
                  </label>
                ))}
                <button onClick={setOutcome}>
                  Aplicar contrato à proposta
                </button>
              </fieldset>
              <fieldset><legend>Política de aprovação</legend><p>Preencha todos os critérios antes de calibrar. Os limites aceitos aparecem em “Campos aceitos e limites”.</p>{Object.entries(((boot?.schema?.$defs as Record<string,{properties?:Record<string,unknown>}>)?.ValidationPolicy?.properties)??{}).map(([field])=><label key={field}>{field}<input type="number" step="any" value={parsedDraft.validation?.[field]??''} onChange={e=>{const next={...parsedDraft.validation};if(e.target.value==='')delete next[field];else next[field]=Number(e.target.value);editField({validation:next});}}/></label>)}</fieldset>
              <fieldset>
                <legend>Famílias de formações</legend>
                {Object.entries(formationLabels).map(([key, label]) => (
                  <label key={key}>
                    <input
                      type="checkbox"
                      checked={parsedDraft.detector.families.includes(key)}
                      onChange={(e) =>
                        editField({
                          detector: {
                            ...parsedDraft.detector,
                            families: e.target.checked
                              ? [...parsedDraft.detector.families, key]
                              : parsedDraft.detector.families.filter(
                                  (f) => f !== key,
                                ),
                          },
                        })
                      }
                    />
                    {label}
                  </label>
                ))}
              </fieldset>
            </>
          )}
          <label>
            Configuração completa do estudo (JSON)
            <textarea
              aria-label="Configuração do estudo JSON"
              value={draft}
              spellCheck={false}
              onChange={(e) => {
                setDraft(e.target.value);
                setValidated(null);
              }}
            />
          </label>
          <details>
            <summary>Campos aceitos e limites</summary>
            <pre>{JSON.stringify(boot?.schema, null, 2)}</pre>
          </details>
          <button disabled={busy} onClick={validate}>
            Validar proposta
          </button>
          <button disabled={busy || validated !== draft} onClick={save}>
            Salvar configuração validada
          </button>
          {validated === draft && (
            <p>
              Proposta validada. Salvar cancela pesquisas pendentes desta
              configuração.
            </p>
          )}
        </div>
      )}
      {cfg?.enabled && boot?.capabilities.ready && (
        <div className="mtf-pattern-actions">
          <button
            onClick={() => {
              setCalibrateFor("");
              setRequest((v) => v + 1);
            }}
          >
            Atualizar pesquisa
          </button>
          <button
            disabled={!cfg.validation || !cfg.outcome}
            title="Requer contrato de desfecho e política de validação"
            onClick={() => {
              setCalibrateFor(selection);
              setRequest((v) => v + 1);
            }}
          >
            Calibrar com histórico
          </button>
          {status && status !== "COMPLETE" && (
            <span role="status">{studyStates[status] ?? status}</span>
          )}
        </div>
      )}
      <details><summary>Cobertura do histórico de pesquisa</summary>{historyCoverage===null?<p>Consulta de cobertura indisponível.</p>:historyCoverage.length?historyCoverage.map(f=><p key={f.timeframe}>{f.timeframe.toUpperCase()} · {f.accepted} de {f.expected} candles · {f.gaps} lacunas · {studyStates[f.status]??f.status}<small>Capturado em {date(f.ingested_at)}. Complemento exclusivo da pesquisa; coleta operacional preservada.</small></p>):<p>Histórico complementar ainda não preparado para este ativo.</p>}</details>
      {!snapshot&&<ReadingSlot target={summaryTarget}><div className="mtf-pattern-grid"><article><h3>Leitura da formação</h3><p>{error||(!cfg?.enabled?'Estudo não habilitado.':studyStates[status]??'Aguardando pesquisa do candle fechado.')}</p></article><article><h3>Probabilidade estimada</h3><strong className="mtf-pattern-probability">—</strong><p>{!cfg?.outcome?'Alvo, stop e horizonte não definidos.':!cfg.validation?'Política de aprovação ainda não definida.':'Aguardando modelo aprovado e dados atuais.'}</p></article></div></ReadingSlot>}
      {report != null && (
        <details open>
          <summary>Resultado da calibração</summary>
          <pre>{JSON.stringify(report, null, 2)}</pre>
        </details>
      )}
      {snapshot && (
        <>
          <p className="mtf-muted">
            {fresh
              ? "Candle fechado analisado"
              : "Consulta histórica · leitura vencida"}
            :{" "}
            {snapshot.freshness.closed_at
              ? date(snapshot.freshness.closed_at)
              : "indisponível"}{" "}
            · {studyStates[snapshot.status] ?? snapshot.status}
          </p>
          <ReadingSlot target={summaryTarget}><div className="mtf-pattern-grid">
            <article>
              <h3>Leitura da formação</h3>
              {snapshot.formations.length ? (
                <>
                  <label>
                    Formação selecionada
                    <select
                      aria-label="Formação selecionada"
                      value={selected}
                      onChange={(e) => setSelected(e.target.value)}
                    >
                      {snapshot.formations.map((f) => (
                        <option key={f.id} value={f.id}>
                          {formationLabels[f.family] ?? f.family} ·{" "}
                          {studyStates[f.state] ?? f.state}
                        </option>
                      ))}
                    </select>
                  </label>
                  {active && (
                    <>
                      <p>
                        {active.direction === "UP"
                          ? "Viés de alta"
                          : active.direction === "DOWN"
                            ? "Viés de baixa"
                            : "Sem direção definida"}{" "}
                        · conhecido em {date(active.known_at)}
                      </p>
                      <p>
                        {active.events
                          .map((e) => `${studyReason(e.kind)} · ${date(e.at)}`)
                          .join(" / ") || "Aguardando evento confirmado"}
                      </p>
                      {active.state==='FORMING'&&active.missing_conditions.length>0&&<p className="mtf-warning">Falta confirmar: {active.missing_conditions.map(studyReason).join(' · ')}</p>}
                      <small>Confirmação da formação não aprova uma entrada. Consulte ARMADO, GATILHO, SCORE e VETOS.</small>
                      <details>
                        <summary>Critérios e evidências</summary>
                        <pre>
                          {JSON.stringify(
                            {
                              conditions: active.conditions,
                              missing: active.missing_conditions,
                              coverage: active.coverage,
                            },
                            null,
                            2,
                          )}
                        </pre>
                      </details>
                    </>
                  )}
                </>
              ) : (
                <p>Nenhuma formação elegível nesta janela.</p>
              )}
            </article>
            <article>
              <h3>Probabilidade estimada</h3>
              <small>
                Estimativa da janela atual. A seleção de outra figura não altera
                o estudo.
              </small>
              <strong className="mtf-pattern-probability">
                {pct(probability)}
              </strong>
              <p>
                {probability == null
                  ? fresh
                    ? (studyStates[snapshot.estimate.status] ??
                      snapshot.estimate.status)
                    : "Leitura vencida"
                  : "Alvo antes do stop dentro do horizonte"}
              </p>
              {probability != null && snapshot.estimate.uncertainty && (
                <p>
                  Intervalo {pct(snapshot.estimate.uncertainty.level)}:{" "}
                  {pct(snapshot.estimate.uncertainty.low)}–
                  {pct(snapshot.estimate.uncertainty.high)}
                  <small>
                    Incerteza da calibração, condicionada ao índice de treino;
                    não é intervalo de preço.
                  </small>
                </p>
              )}
              {probability != null && (
                <p>
                  Taxa-base: {pct(snapshot.estimate.baseline)} · N efetivo:{" "}
                  {snapshot.estimate.effective_n?.toFixed(1)}
                </p>
              )}
              {snapshot.outcome_contract ? (
                <p>
                  Alvo +{snapshot.outcome_contract.target_pct}% · Stop −
                  {snapshot.outcome_contract.stop_pct}% · Horizonte{" "}
                  {snapshot.outcome_contract.horizon_seconds ? `${snapshot.outcome_contract.horizon_seconds / 3600} hora(s) após o fechamento` : `${snapshot.outcome_contract.horizon_candles} candles`}.
                  Referência: fechamento; sem custos ou simulação de execução.
                </p>
              ) : (
                <p>Alvo, stop e horizonte não definidos.</p>
              )}
              <p>{snapshot.estimate.reasons.map(studyReason).join(" ")}</p>
            </article>
          </div></ReadingSlot>
          <article>
            <h3>Correspondência histórica</h3>
            <p>
              Distância: {snapshot.similarity.distance?.toFixed(3) ?? "—"} ·
              Semelhantes independentes: {snapshot.similarity.deduplicated_n}.
              Distância menor indica maior semelhança.
            </p>
            <p>
              Frequência histórica descritiva:{" "}
              {pct(snapshot.historical_outcomes.frequency)} (
              {snapshot.historical_outcomes.numerator}/
              {snapshot.historical_outcomes.denominator}) · N efetivo{" "}
              {snapshot.historical_outcomes.effective_n.toFixed(1)}. Não é a
              probabilidade calibrada.
            </p>
            <p>
              Ambíguos completos contam como não sucesso; incompletos ficam fora
              do denominador.{" "}
              {Object.entries(snapshot.historical_outcomes.class_counts)
                .map(([k, v]) => `${k}: ${v}`)
                .join(" · ")}
            </p>
            <button onClick={() => setMatchOpen((v) => !v)}>
              {matchOpen ? "Recolher exemplos" : "Ver exemplos históricos"}
            </button>
            {matchOpen && (
              <>
                {matchError && <p role="alert">{matchError}</p>}
                {!matches && !matchError && <p>Carregando exemplos…</p>}
                {matches?.items.map((m) => (
                  <figure key={m.start}>
                    <figcaption>
                      {date(m.start)} · distância {m.distance.toFixed(3)} ·{" "}
                      {m.outcome.state}
                    </figcaption>
                    <Trace
                      current={matches.current_window}
                      match={m.candles}
                      continuation={m.continuation}
                    />
                    <small>
                      Azul: janela atual. Cinza: exemplo histórico. Pontilhado:
                      desfecho observado, não projeção.
                    </small>
                    <details>
                      <summary>Contribuições à distância</summary>
                      <pre>{JSON.stringify(m.contributions, null, 2)}</pre>
                    </details>
                  </figure>
                ))}
                {offset > 0 && (
                  <button
                    onClick={() => {
                      setOffset(0);
                      setMatches(null);
                    }}
                  >
                    Primeiros exemplos
                  </button>
                )}
                {matches?.next_offset != null && (
                  <button
                    onClick={() => {
                      setOffset(matches.next_offset!);
                      setMatches(null);
                    }}
                  >
                    Próximos exemplos
                  </button>
                )}
              </>
            )}
          </article>
          <details>
            <summary>Cobertura e rastreabilidade</summary>
            <p>{snapshot.reasons.map(studyReason).join(" ")}</p>
            <pre>
              {JSON.stringify(
                {
                  coverage: snapshot.coverage,
                  study_hash: snapshot.study_hash,
                  source_hash: snapshot.source_hash,
                  data_hash: snapshot.data_hash,
                  model: snapshot.estimate.calibration_id,
                },
                null,
                2,
              )}
            </pre>
          </details>
        </>
      )}
    </section>
  );
}
