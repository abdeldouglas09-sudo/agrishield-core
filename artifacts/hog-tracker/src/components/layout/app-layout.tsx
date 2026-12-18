import { Link, useLocation } from "wouter";
import { LayoutDashboard, Crosshair, History, List, RadioTower, Activity, Map, Cpu, Video, ScanEye, BrainCircuit } from "lucide-react";
import { useOperator } from "@/lib/auth";
import { cn } from "@/lib/utils";

interface AppLayoutProps {
  children: React.ReactNode;
}

export function AppLayout({ children }: AppLayoutProps) {
  const [location] = useLocation();
  const { operator, logout } = useOperator();

  const navItems = [
    { href: "/", label: "Dashboard", icon: LayoutDashboard },
    { href: "/drone", label: "Drone Control", icon: RadioTower },
    { href: "/ai", label: "AI Command", icon: BrainCircuit },
    { href: "/detect", label: "Detection Lab", icon: Crosshair },
    { href: "/history", label: "History", icon: History },
    { href: "/sessions", label: "Sessions", icon: List },
    { href: "/map", label: "Live Map", icon: Map },
    { href: "/cameras", label: "Cameras", icon: Video },
    { href: "/vision", label: "AI Vision", icon: ScanEye },
    { href: "/simulation", label: "Simulation", icon: Cpu },
  ];

  return (
    <div className="min-h-[100dvh] flex flex-col md:flex-row bg-background text-foreground dark">
      {/* Sidebar */}
      <aside className="w-full md:w-64 border-b md:border-b-0 md:border-r border-border bg-card flex flex-col shrink-0">
        <div className="p-4 border-b border-border flex items-center gap-3">
          <Activity className="w-6 h-6 text-primary" />
          <div>
            <h1 className="font-bold text-sm tracking-wider uppercase">Wild Hog Tracker</h1>
            <div className="text-[10px] text-muted-foreground uppercase flex items-center gap-1">
              <span className="w-2 h-2 rounded-full bg-green-500 animate-pulse"></span>
              System Online
            </div>
          </div>
        </div>

        <nav className="flex-1 p-2 space-y-1 overflow-x-auto md:overflow-x-visible flex md:block">
          {navItems.map((item) => {
            const isActive = location === item.href;
            const Icon = item.icon;
            
            return (
              <Link key={item.href} href={item.href}>
                <span
                  className={cn(
                    "flex items-center gap-3 px-3 py-2 text-sm font-medium transition-colors cursor-pointer rounded-sm whitespace-nowrap",
                    isActive
                      ? "bg-primary/10 text-primary border border-primary/20"
                      : "text-muted-foreground hover:bg-muted hover:text-foreground"
                  )}
                >
                  <Icon className="w-4 h-4" />
                  {item.label}
                </span>
              </Link>
            );
          })}
        </nav>
        {operator && (
          <div className="p-3 border-t border-border text-xs text-muted-foreground flex items-center justify-between gap-2">
            <span>{operator.username} · {operator.role}{operator.emergency ? " · emergency" : ""}</span>
            <button type="button" className="underline hover:text-foreground" onClick={() => void logout()}>Log out</button>
          </div>
        )}
      </aside>

      {/* Main Content */}
      <main className="flex-1 overflow-auto p-4 md:p-6 bg-background relative">
        <div className="absolute inset-0 pointer-events-none bg-[radial-gradient(ellipse_at_center,_var(--tw-gradient-stops))] from-primary/5 via-background/0 to-background/0 opacity-50 mix-blend-screen" />
        <div className="relative z-10 max-w-6xl mx-auto space-y-6">
          {children}
        </div>
      </main>
    </div>
  );
}
