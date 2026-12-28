import {
  useEffect,
  useId,
  useRef,
  useState,
  type FormEvent,
  type KeyboardEvent,
} from "react";
import { createPortal } from "react-dom";
import {
  asImportAccount,
  captureImportAccount,
  lookUpLichessAccount,
  problemOf,
  startLichessImport,
  type ImportAccount,
  type LichessAccount,
  type LichessImportCounts,
  type LichessImportOutcome,
  type LichessImportPeriod,
  type LichessImportProblem,
  type LichessImportRun,
} from "../services/lichessImport";
import { getLichessImports, type LichessImports } from "../utils/api";
import { keepTabInside } from "../utils/keepTabInside";
import {
  IMPORT_PROBLEM_TEXT,
  outcomeNotes,
  skippedLines,
} from "./LichessImportDialog.helpers";
import "./LichessImportDialog.css";

interface LichessImportDialogProps {
  /** The signed-in user. The import writes to this account or stops. */
  userId: number;
  onStart: () => void;
  /** The run is over. Called even after the dialog has unmounted. */
  onEnd: (outcome: LichessImportOutcome) => void;
  /** Someone else is signed in now. Called even after the dialog has unmounted. */
  onAccountChanged: () => void;
  /** Can come before `onEnd`: a stopped run waits for the upload on its way. */
  onClose: () => void;
}

/** A checked request, which starts at once or after the user confirms the account. */
interface Plan {
  account: ImportAccount;
  lichess: LichessAccount;
  imports: LichessImports;
}

type Step =
  | { name: "form" }
  | { name: "confirm"; plan: Plan }
  | { name: "running"; counts: LichessImportCounts; stopping: boolean }
  | { name: "summary"; outcome: LichessImportOutcome };

const TITLES: Record<Exclude<Step["name"], "confirm">, string> = {
  form: "Import from Lichess",
  running: "Importing games",
  summary: "Import from Lichess",
};

const PERIODS: { value: LichessImportPeriod; label: string }[] = [
  { value: "year", label: "Last 12 months" },
  { value: "all", label: "All time" },
];

const NO_COUNTS: LichessImportCounts = {
  found: 0,
  imported: 0,
  alreadyImported: 0,
  skipped: 0,
  failed: 0,
  newTargets: 0,
};

const readImports = async (
  userId: number,
  signal: AbortSignal,
): Promise<{ account: ImportAccount; imports: LichessImports }> => {
  const account = await captureImportAccount(userId);
  const imports = await asImportAccount(account, (token) =>
    getLichessImports(token, signal),
  );
  return { account, imports };
};

function Counts({ counts }: { counts: LichessImportCounts }) {
  const rows: [string, number][] = [
    ["Imported", counts.imported],
    ["Already imported", counts.alreadyImported],
    ["Skipped", counts.skipped],
    ["Failed", counts.failed],
    ["New ghost targets", counts.newTargets],
  ];
  return (
    <dl className="lichess-import__counts">
      {rows.map(([label, count]) => (
        <div key={label}>
          <dt>{label}</dt>
          <dd>{count}</dd>
        </div>
      ))}
    </dl>
  );
}

function AccountFacts({ lichess }: { lichess: LichessAccount }) {
  const rows: [string, number | null][] = [
    ["Blitz", lichess.blitz],
    ["Rapid", lichess.rapid],
    ["Games", lichess.games],
    ["Joined", lichess.joinedYear],
  ];
  return (
    <dl className="lichess-import__counts">
      {rows.map(([label, value]) => (
        <div key={label}>
          <dt>{label}</dt>
          <dd>{value ?? "\u2014"}</dd>
        </div>
      ))}
    </dl>
  );
}

/**
 * Imports a player's Lichess games. While it runs, closing it stops the import and keeps
 * the dialog for the summary; closing it again does not wait for that.
 */
function LichessImportDialog({
  userId,
  onStart,
  onEnd,
  onAccountChanged,
  onClose,
}: LichessImportDialogProps) {
  const [step, setStep] = useState<Step>({ name: "form" });
  // Null until typed in, so that the last-used name can arrive late.
  const [typedName, setTypedName] = useState<string | null>(null);
  const [lastUsername, setLastUsername] = useState<string | null>(null);
  const [period, setPeriod] = useState<LichessImportPeriod>("year");
  const [checking, setChecking] = useState(false);
  const [problem, setProblem] = useState<LichessImportProblem | null>(null);
  const titleId = useId();
  const problemId = useId();
  const dialogRef = useRef<HTMLDivElement>(null);
  const nameRef = useRef<HTMLInputElement>(null);
  const checkRef = useRef<AbortController | null>(null);
  const runRef = useRef<LichessImportRun | null>(null);
  const username = typedName ?? lastUsername ?? "";

  useEffect(() => {
    return () => {
      checkRef.current?.abort();
      runRef.current?.stop();
    };
  }, []);

  useEffect(() => {
    const controller = new AbortController();
    readImports(userId, controller.signal)
      .then(({ imports }) => {
        if (!controller.signal.aborted) setLastUsername(imports.last_username);
      })
      // Only the prefilled name is missing; submitting reads the imports again.
      .catch(() => {});
    return () => controller.abort();
  }, [userId]);

  // The name can arrive just before the user types, who then means to replace it.
  useEffect(() => {
    const field = nameRef.current;
    if (lastUsername && field?.value === lastUsername) field.select();
  }, [lastUsername]);

  useEffect(() => {
    const previousFocus = document.activeElement;
    const previousOverflow = document.body.style.overflow;
    document.body.style.overflow = "hidden";
    return () => {
      document.body.style.overflow = previousOverflow;
      if (previousFocus instanceof HTMLElement) previousFocus.focus();
    };
  }, []);

  // The control that had the focus is gone after a change of step.
  useEffect(() => {
    if (step.name === "form") nameRef.current?.focus();
    else dialogRef.current?.focus();
  }, [step.name]);

  const start = async ({ account, lichess, imports }: Plan) => {
    const run = startLichessImport({
      account,
      username: lichess.username,
      period,
      knownIds: imports.external_ids,
      onProgress: (counts) =>
        setStep((current) =>
          current.name === "running" ? { ...current, counts } : current,
        ),
    });
    runRef.current = run;
    setStep({ name: "running", counts: NO_COUNTS, stopping: false });
    onStart();
    const outcome = await run.outcome;
    runRef.current = null;
    if (outcome.problem === "account_changed") onAccountChanged();
    setStep({ name: "summary", outcome });
    onEnd(outcome);
  };

  const submit = async (event: FormEvent) => {
    event.preventDefault();
    if (checking) return;
    const controller = new AbortController();
    checkRef.current = controller;
    setChecking(true);
    setProblem(null);
    try {
      const lichess = await lookUpLichessAccount(username, controller.signal);
      const plan = { lichess, ...(await readImports(userId, controller.signal)) };
      if (controller.signal.aborted) return;
      const { last_username: last } = plan.imports;
      setLastUsername(last);
      if (last?.toLowerCase() === lichess.username.toLowerCase()) void start(plan);
      else setStep({ name: "confirm", plan });
    } catch (error) {
      if (!controller.signal.aborted) setProblem(problemOf(error));
    } finally {
      if (!controller.signal.aborted) setChecking(false);
    }
  };

  const requestClose = () => {
    if (step.name === "running" && !step.stopping) {
      runRef.current?.stop();
      setStep({ ...step, stopping: true });
    } else {
      onClose();
    }
  };

  const handleKeyDown = (event: KeyboardEvent) => {
    // The page behind has shortcuts of its own, such as the arrow keys of the board.
    event.stopPropagation();
    if (event.key === "Escape") {
      // Holding the key down stops a run, but does not also close the dialog.
      if (!event.repeat) requestClose();
    } else if (dialogRef.current) keepTabInside(event, dialogRef.current);
  };

  return createPortal(
    <div
      className="lichess-import__backdrop"
      onMouseDown={(event) => {
        if (event.target === event.currentTarget) requestClose();
      }}
      onKeyDown={handleKeyDown}
    >
      <div
        ref={dialogRef}
        className="lichess-import"
        role="dialog"
        aria-modal="true"
        aria-labelledby={titleId}
        tabIndex={-1}
      >
        <h2 id={titleId} className="lichess-import__title">
          {step.name === "confirm"
            ? `Import games of ${step.plan.lichess.username}?`
            : TITLES[step.name]}
        </h2>

        {step.name === "form" && (
          <form className="lichess-import__body" onSubmit={submit} noValidate>
            <p>
              Imports your blitz, rapid, classical and correspondence games that
              already have a computer analysis on Lichess.
            </p>
            <label className="lichess-import__field">
              Lichess username
              <input
                ref={nameRef}
                type="text"
                value={username}
                maxLength={40}
                autoCapitalize="none"
                autoComplete="off"
                autoCorrect="off"
                spellCheck={false}
                readOnly={checking}
                aria-invalid={problem === "invalid_username"}
                aria-describedby={problem ? problemId : undefined}
                onChange={(event) => setTypedName(event.target.value)}
              />
            </label>
            <fieldset className="lichess-import__periods">
              <legend>Period</legend>
              {PERIODS.map(({ value, label }) => (
                <label key={value}>
                  <input
                    type="radio"
                    name={`${titleId}-period`}
                    checked={period === value}
                    disabled={checking}
                    onChange={() => setPeriod(value)}
                  />
                  {label}
                </label>
              ))}
            </fieldset>
            {problem && (
              <p id={problemId} className="lichess-import__problem" role="alert">
                {IMPORT_PROBLEM_TEXT[problem]}
              </p>
            )}
            <div className="lichess-import__actions">
              <button type="button" className="chess-button" onClick={requestClose}>
                Cancel
              </button>
              {/* aria-disabled, because disabled would drop the focus. */}
              <button
                type="submit"
                className="chess-button primary"
                aria-disabled={checking}
              >
                {checking ? "Checking\u2026" : "Continue"}
              </button>
            </div>
          </form>
        )}

        {step.name === "confirm" && (
          <div className="lichess-import__body">
            <AccountFacts lichess={step.plan.lichess} />
            <p>
              <a
                href={step.plan.lichess.url}
                target="_blank"
                rel="noopener noreferrer"
              >
                View the profile on Lichess
              </a>
            </p>
            {step.plan.imports.last_username && (
              <p>Your last import was from {step.plan.imports.last_username}.</p>
            )}
            <p>
              These games will count toward your Elo. You can{"\u2019"}t remove them
              yet, so check that this is your account.
            </p>
            <div className="lichess-import__actions">
              <button
                type="button"
                className="chess-button"
                onClick={() => setStep({ name: "form" })}
              >
                Change name
              </button>
              <button
                type="button"
                className="chess-button primary"
                onClick={() => void start(step.plan)}
              >
                Import
              </button>
            </div>
          </div>
        )}

        {step.name === "running" && (
          <div className="lichess-import__body">
            <progress className="lichess-import__progress" aria-label="Importing" />
            <p>Games read from Lichess, newest first: {step.counts.found}</p>
            <Counts counts={step.counts} />
            <p role="status">
              {step.stopping
                ? "Waiting for the last upload. You can close this without waiting."
                : "Keep this page open. If you stop, a later import gets the rest."}
            </p>
            <div className="lichess-import__actions">
              {step.stopping && (
                <button type="button" className="chess-button" onClick={onClose}>
                  Close
                </button>
              )}
              {/* Stays in place, so that a double click on Stop does not close. */}
              <button
                type="button"
                className="chess-button"
                aria-disabled={step.stopping}
                onClick={step.stopping ? undefined : requestClose}
              >
                {step.stopping ? "Stopping\u2026" : "Stop"}
              </button>
            </div>
          </div>
        )}

        {step.name === "summary" && (
          <div className="lichess-import__body">
            {step.outcome.counts.found > 0 && (
              <Counts counts={step.outcome.counts} />
            )}
            <div role="status">
              {outcomeNotes(step.outcome, period).map((note) => (
                <p key={note}>{note}</p>
              ))}
            </div>
            {step.outcome.counts.skipped > 0 && (
              <div>
                <p>Skipped:</p>
                <ul className="lichess-import__skipped">
                  {skippedLines(step.outcome).map((line) => (
                    <li key={line}>{line}</li>
                  ))}
                </ul>
              </div>
            )}
            <div className="lichess-import__actions">
              <button
                type="button"
                className="chess-button"
                onClick={() => setStep({ name: "form" })}
              >
                Import again
              </button>
              <button
                type="button"
                className="chess-button primary"
                onClick={onClose}
              >
                Done
              </button>
            </div>
          </div>
        )}
      </div>
    </div>,
    document.body,
  );
}

export default LichessImportDialog;
