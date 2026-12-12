import { Alert, Button, Card, Spinner } from "@heroui/react";
import { RefreshCw, RouterIcon } from "lucide-react";
import { useCallback, useEffect, useState } from "react";
import { basePath } from "@/lib/base-path";

type EgressIP = {
  ip: string;
  probe: string;
};

export function NetworkPage() {
  const [result, setResult] = useState<EgressIP | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [isLoading, setIsLoading] = useState(true);

  const refresh = useCallback(async () => {
    setIsLoading(true);
    setError(null);
    try {
      const response = await fetch(`${basePath}/api/network/egress-ip`);
      if (!response.ok) throw new Error("Could not reach the IP check service.");
      setResult((await response.json()) as EgressIP);
    } catch (reason) {
      setResult(null);
      setError(
        reason instanceof Error ? reason.message : "Unable to read network status.",
      );
    } finally {
      setIsLoading(false);
    }
  }, []);

  useEffect(() => {
    void refresh();
  }, [refresh]);

  return (
    <section className="mx-auto max-w-2xl">
      <div className="mb-6 flex items-center justify-between gap-4">
        <h1 className="text-foreground text-2xl font-bold">Network status</h1>
        <Button variant="secondary" onPress={() => void refresh()} isDisabled={isLoading}>
          {isLoading ? <Spinner color="current" size="sm" /> : <RefreshCw className="h-4 w-4" />}
          Refresh
        </Button>
      </div>

      <Card className="p-6">
        <div className="flex items-center gap-3">
          <div className="bg-accent/10 text-accent rounded-xl p-3">
            <RouterIcon className="h-6 w-6" />
          </div>
          <div>
            <p className="text-muted text-sm">Yubal public egress IP</p>
            {isLoading ? (
              <p className="text-muted mt-1 flex items-center gap-2 text-sm">
                <Spinner color="current" size="sm" /> Checking…
              </p>
            ) : result ? (
              <p className="text-foreground mt-1 font-mono text-2xl">{result.ip}</p>
            ) : (
              <p className="text-muted mt-1">Unavailable</p>
            )}
          </div>
        </div>
        {result && !isLoading && (
          <p className="text-muted mt-5 text-sm">
            Observed by {result.probe}. If Yubal and YouTube Music use the same VPN
            egress route, this is the address YouTube Music should see.
          </p>
        )}
        {error && !isLoading && (
          <Alert className="mt-5" status="warning">
            <Alert.Content>
              <Alert.Title>IP check failed</Alert.Title>
              <Alert.Description>{error}</Alert.Description>
            </Alert.Content>
          </Alert>
        )}
      </Card>
    </section>
  );
}
