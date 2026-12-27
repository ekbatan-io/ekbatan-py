import com.github.kagkarlsson.scheduler.task.ExecutionComplete;
import com.github.kagkarlsson.scheduler.task.schedule.CronSchedule;
import com.github.kagkarlsson.scheduler.task.schedule.CronStyle;
import java.io.BufferedReader;
import java.io.InputStreamReader;
import java.io.PrintStream;
import java.nio.charset.StandardCharsets;
import java.time.Instant;
import java.time.ZoneId;

/**
 * Java db-scheduler's own CronSchedule (16.12.0, cron-utils 9.2.1 shaded inside it), answering
 * lines "style TAB pattern TAB zone TAB start(ISO instant) TAB count" with one line each:
 * "OK TAB t1 TAB t2 ..." - each the next execution after the one before, as the scheduler chains
 * them, as UTC instants - or "ERR TAB class" when the constructor refuses the pattern, or
 * "RUNERR TAB class TAB t1 ..." when computing a time throws (times given before it).
 * A pattern that never fires gives db-scheduler's NEVER, 2500-01-01T12:00:00Z, and stops there.
 */
public class CronOracle {
  public static void main(String[] args) throws Exception {
    BufferedReader in = new BufferedReader(new InputStreamReader(System.in, StandardCharsets.UTF_8));
    PrintStream out = new PrintStream(System.out, false, StandardCharsets.UTF_8);
    String line;
    while ((line = in.readLine()) != null) {
      String[] f = line.split("\t", -1);
      CronSchedule schedule;
      try {
        schedule = new CronSchedule(f[1], ZoneId.of(f[2]), CronStyle.valueOf(f[0]));
      } catch (Throwable e) {
        out.println("ERR\t" + e.getClass().getSimpleName());
        continue;
      }
      Instant t = Instant.parse(f[3]);
      int n = Integer.parseInt(f[4]);
      StringBuilder sb = new StringBuilder();
      String status = "OK";
      try {
        for (int i = 0; i < n; i++) {
          Instant next = schedule.getNextExecutionTime(ExecutionComplete.simulatedSuccess(t));
          sb.append('\t').append(next);
          if (next.equals(t) || next.getEpochSecond() > 253402300799L) {
            break;
          }
          t = next;
        }
      } catch (Throwable e) {
        status = "RUNERR\t" + e.getClass().getSimpleName();
      }
      out.println(status + sb);
    }
    out.flush();
  }
}
