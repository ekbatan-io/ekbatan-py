import com.github.kagkarlsson.scheduler.Scheduler;
import com.github.kagkarlsson.scheduler.SchedulerClient;
import com.github.kagkarlsson.scheduler.task.helper.OneTimeTask;
import com.github.kagkarlsson.scheduler.task.helper.Tasks;
import java.sql.*;
import java.time.*;
import java.util.concurrent.*;
import javax.sql.DataSource;

public class TableNameOracle {
    public static void main(String[] a) throws Exception {
        String url = a[0], table = a[1];
        DataSource ds = url.startsWith("jdbc:postgresql") ? pg(url) : my(url);
        CountDownLatch ran = new CountDownLatch(1);
        OneTimeTask<Void> task = Tasks.oneTime("probe-task").execute((inst, ctx) -> ran.countDown());
        SchedulerClient client = SchedulerClient.Builder.create(ds, task).tableName(table).build();
        client.scheduleIfNotExists(task.instance("one"), Instant.now());
        System.out.println("PROBE upstream.client_sees: " + client.getScheduledExecutions().size());
        Scheduler s = Scheduler.create(ds, task).tableName(table).pollingInterval(Duration.ofMillis(200)).build();
        s.start();
        System.out.println("PROBE upstream.ran: " + ran.await(10, TimeUnit.SECONDS));
        s.stop();
    }
    static DataSource pg(String url) throws Exception {
        var d = new org.postgresql.ds.PGSimpleDataSource(); d.setUrl(url); return d;
    }
    static DataSource my(String url) throws Exception {
        var d = new com.mysql.cj.jdbc.MysqlDataSource(); d.setUrl(url); return d;
    }
}
