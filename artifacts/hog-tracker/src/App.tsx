import { Switch, Route, Router as WouterRouter } from "wouter";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { Toaster } from "@/components/ui/toaster";
import { TooltipProvider } from "@/components/ui/tooltip";
import NotFound from "@/pages/not-found";
import { AppLayout } from "@/components/layout/app-layout";
import Dashboard from "@/pages/dashboard";
import Detect from "@/pages/detect";
import History from "@/pages/history";
import Sessions from "@/pages/sessions";
import Drone from "@/pages/drone";
import MapPage from "@/pages/map";
import SimulationPage from "@/pages/simulation";
import CamerasPage from "@/pages/cameras";

const queryClient = new QueryClient({
  defaultOptions: {
    queries: {
      retry: false,
      refetchOnWindowFocus: false,
    },
  },
});

function Router() {
  return (
    <AppLayout>
      <Switch>
        <Route path="/" component={Dashboard} />
        <Route path="/detect" component={Detect} />
        <Route path="/history" component={History} />
        <Route path="/sessions" component={Sessions} />
        <Route path="/drone" component={Drone} />
        <Route path="/map" component={MapPage} />
        <Route path="/simulation" component={SimulationPage} />
        <Route path="/cameras" component={CamerasPage} />
        <Route component={NotFound} />
      </Switch>
    </AppLayout>
  );
}

function App() {
  return (
    <QueryClientProvider client={queryClient}>
      <TooltipProvider>
        <WouterRouter base={import.meta.env.BASE_URL.replace(/\/$/, "")}>
          <Router />
        </WouterRouter>
        <Toaster />
      </TooltipProvider>
    </QueryClientProvider>
  );
}

export default App;
