<script>
  import Badge from "./Badge.svelte";

  let { ink } = $props();
  const tone = $derived(ink?.status === "pushed" || ink?.status === "pulled" ? "ok" : "warn");
</script>

{#if ink}<Badge {tone}>{ink.status}</Badge>{/if}
