import { useEffect, useState } from "react";
import { AuthProvider, useAuth } from "./state/AuthContext";
import { AuthScreens } from "./components/AuthScreens";
import { StatusStrip } from "./components/StatusStrip";
import { Dropzone } from "./components/Dropzone";
import { UploadQueueView, useUploadQueue } from "./components/UploadQueue";
import { FileGrid } from "./components/FileGrid";
import { Toaster } from "./components/Toaster";
import { Icon } from "./components/Icon";

export default function App(): React.JSX.Element {
  return (
    <AuthProvider>
      <Shell />
      <Toaster />
    </AuthProvider>
  );
}

function Shell(): React.JSX.Element | null {
  const { user, ready, logout } = useAuth();
  // Bumping this refetches page 1 of the grid (uploads landed).
  const [refreshSignal, setRefreshSignal] = useState(0);
  const queue = useUploadQueue(() => setRefreshSignal((n) => n + 1));
  const queueReset = queue.reset;

  // A different account must never inherit the previous one's queue rows (or
  // its in-flight uploads, whose token is gone).
  useEffect(() => {
    queueReset();
  }, [user?.id, queueReset]);

  if (!ready) return <div className="boot">Connecting…</div>;
  if (!user) return <AuthScreens />;

  return (
    <div className="app">
      <header className="topbar">
        <span className="wordmark">
          <Icon name="mark" size={16} className="mark" />
          <span>
            smart-file<span className="wordmark-tail">-handler</span>
          </span>
        </span>
        <StatusStrip />
        <span className="user-email" title={user.email}>
          {user.email}
        </span>
        <button className="btn ghost logout" onClick={() => void logout()}>
          Log out
        </button>
      </header>

      <main>
        <div className="rail">
          <Dropzone onFiles={queue.addFiles} />
          <UploadQueueView queue={queue} />
        </div>
        <FileGrid refreshSignal={refreshSignal} />
      </main>
    </div>
  );
}
