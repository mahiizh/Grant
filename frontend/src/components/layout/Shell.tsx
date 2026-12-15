import { Outlet, useNavigate } from "react-router-dom";
import { Sidebar } from "./Sidebar";
import { Header } from "./Header";
import { CommandMenu } from "../../features/CommandMenu";
import { KeyboardShortcutsModal } from "../../features/KeyboardShortcutsModal";
import { useApp } from "../../context/AppContext";
import { Toaster } from "sonner";

export function Shell() {
  const { commandOpen, setCommandOpen, theme } = useApp();
  const navigate = useNavigate();

  const handleSelectEntity = (entityId: string, groupId?: string) => {
    const params = new URLSearchParams({ entity: entityId });
    if (groupId) params.set("group", groupId);
    navigate(`/graph?${params.toString()}`);
  };

  const handleSelectGroup = (groupId?: string) => {
    if (groupId) {
      navigate(`/graph?group=${encodeURIComponent(groupId)}`);
    } else {
      navigate("/graph");
    }
  };

  return (
    <div className="flex h-screen w-screen overflow-hidden bg-background text-foreground">
      {/* Collapsible Left Sidebar */}
      <Sidebar />

      {/* Main Content Area */}
      <div className="flex-1 flex flex-col min-w-0 h-screen overflow-hidden">
        <Header />
        <main className="flex-1 min-h-0 flex flex-col overflow-hidden bg-zinc-950">
          <Outlet />
        </main>
      </div>

      {/* Global Command Menu (Cmd+K) */}
      <CommandMenu
        open={commandOpen}
        onOpenChange={setCommandOpen}
        onSelectEntity={handleSelectEntity}
        onSelectGroup={handleSelectGroup}
      />

      {/* Global Keyboard Shortcuts Modal (?) */}
      <KeyboardShortcutsModal />

      {/* Sonner Toast Notifications */}
      <Toaster
        position="bottom-right"
        theme={theme === "light" ? "light" : "dark"}
        toastOptions={{
          className: "bg-zinc-900 border border-zinc-800 text-zinc-100 font-sans text-xs",
        }}
      />
    </div>
  );
}
