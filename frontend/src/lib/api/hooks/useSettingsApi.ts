import { useQuery } from "@tanstack/react-query";
import { apiClient, formatApiError } from "../client";

export function useSettingsApi() {
  return useQuery({
    queryKey: ["settings"],
    queryFn: async () => {
      const { data, error } = await apiClient.GET("/settings");
      if (error) throw new Error(formatApiError(error, "Failed to fetch settings"));
      return data;
    },
  });
}

export function useStoreHealth() {
  return useQuery({
    queryKey: ["store-health"],
    queryFn: async () => {
      const { data, error } = await apiClient.GET("/health/ready");
      if (error) throw new Error("Health check failed");
      return data;
    },
    refetchInterval: 10000,
  });
}
