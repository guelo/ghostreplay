import "./LichessLink.css";

/** Marks a game imported from Lichess and links back to it there. */
function LichessLink({ href }: { href: string }) {
  return (
    <a
      className="lichess-link"
      href={href}
      target="_blank"
      rel="noopener noreferrer"
      aria-label="View this game on Lichess"
    >
      Lichess
    </a>
  );
}

export default LichessLink;
