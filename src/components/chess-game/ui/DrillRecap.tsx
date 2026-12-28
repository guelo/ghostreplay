export type DrillRecapProps = {
  /** The line the drill was about, "Najdorf Variation, 6.Bg5". */
  target?: string | null;
  runText: string | null;
  /** What changed deeper in the line. */
  deeperText: string | null;
  tallyText: string | null;
};

/** What a drill achieved, shown between drills. The caller supplies the headline. */
const DrillRecap = ({ target, runText, deeperText, tallyText }: DrillRecapProps) => (
  <>
    {[target, runText, deeperText, tallyText].map(
      (text, index) =>
        text && (
          <p key={index} className="drill-stop-banner__detail">
            {text}
          </p>
        ),
    )}
  </>
);

export default DrillRecap;
