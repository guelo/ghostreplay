import { useNavigate } from "react-router-dom";
import ChessGame from "../components/ChessGame";
import AppNav from "../components/AppNav";
import "./GamePage.css";

function GamePage() {
  const navigate = useNavigate();

  return (
    <main className="app-shell game-page">
      <AppNav />

      <ChessGame
        onViewAnalysis={(sessionId) =>
          navigate(sessionId ? `/game?id=${sessionId}` : "/history")
        }
      />
    </main>
  );
}

export default GamePage;
