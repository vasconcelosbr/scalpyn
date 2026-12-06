import type {
  IChartApi,
  ISeriesApi,
  ISeriesPrimitive,
  SeriesAttachedParameter,
  Time,
} from "lightweight-charts";
import type { Formation } from "@/lib/mtfPatterns";
interface CanvasTarget {
  useMediaCoordinateSpace(
    callback: (scope: {
      context: CanvasRenderingContext2D;
      mediaSize: { width: number; height: number };
    }) => void,
  ): void;
}
/** Observational overlay only. Does not create series, price lines or trade markers. */
export class FormationPrimitive implements ISeriesPrimitive<Time> {
  private chart?: IChartApi;
  private series?: ISeriesApi<"Candlestick">;
  private update?: () => void;
  constructor(
    private formation: Formation | null,
    private light: boolean,
  ) {}
  attached({ chart, series, requestUpdate }: SeriesAttachedParameter<Time>) {
    this.chart = chart;
    this.series = series as ISeriesApi<"Candlestick">;
    this.update = requestUpdate;
    requestUpdate();
  }
  detached() {
    this.chart = undefined;
    this.series = undefined;
    this.update = undefined;
  }
  set(formation: Formation | null, light: boolean) {
    this.formation = formation;
    this.light = light;
    this.update?.();
  }
  updateAllViews() {}
  paneViews() {
    return [
      {
        zOrder: () => "top" as const,
        renderer: () => ({
          draw: (target: CanvasTarget) =>
            target.useMediaCoordinateSpace(({ context: ctx }) => {
              if (!this.chart || !this.series || !this.formation) return;
              ctx.save();
              ctx.strokeStyle = this.light ? "#0369a1" : "#67e8f9";
              ctx.lineWidth = 2;
              ctx.setLineDash([6, 4]);
              for (const line of this.formation.geometry.lines) {
                let started = false;
                ctx.beginPath();
                for (const point of line.points) {
                  const x = this.chart
                    .timeScale()
                    .timeToCoordinate(point.time as Time);
                  const y = this.series.priceToCoordinate(point.price);
                  if (
                    x == null ||
                    y == null ||
                    !Number.isFinite(x) ||
                    !Number.isFinite(y)
                  ) {
                    started = false;
                    continue;
                  }
                  if (!started) {
                    ctx.moveTo(x, y);
                    started = true;
                  } else ctx.lineTo(x, y);
                }
                ctx.stroke();
              }
              ctx.restore();
            }),
        }),
      },
    ];
  }
}
