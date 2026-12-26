import java.math.BigDecimal;
import tools.jackson.databind.DeserializationFeature;
import tools.jackson.databind.ObjectMapper;
import tools.jackson.databind.json.JsonMapper;

/**
 * What Java's Ekbatan makes of a JSON value in a number field of an event, recorded so Python's
 * typed reader can be checked against it without Java. Each line of input.txt is one JSON value;
 * each output line is "PROBE <field> <value> <result>", where the field is long, Long, double,
 * Double or BigDecimal and the result is "Type:value", "null" or "REFUSED".
 *
 * Read the way Java's local event handler reads a payload: the column into a tree with Ekbatan's
 * exact mapper (USE_BIG_DECIMAL_FOR_FLOATS), then into the event with a plain JsonMapper.
 * Jackson 3.1.8, the version Ekbatan for Java builds with.
 */
public class NumberText {
  public record PrimitiveLong(long v) {}
  public record BoxedLong(Long v) {}
  public record PrimitiveDouble(double v) {}
  public record BoxedDouble(Double v) {}
  public record Big(BigDecimal v) {}

  public static void main(String[] args) throws Exception {
    ObjectMapper exact = JsonMapper.builder().enable(DeserializationFeature.USE_BIG_DECIMAL_FOR_FLOATS).build();
    ObjectMapper plain = JsonMapper.builder().build();
    Object[][] fields = {
      {"long", PrimitiveLong.class}, {"Long", BoxedLong.class}, {"double", PrimitiveDouble.class},
      {"Double", BoxedDouble.class}, {"BigDecimal", Big.class},
    };
    java.util.List<String> inputs = java.nio.file.Files.readAllLines(java.nio.file.Path.of(args[0]));
    for (Object[] field : fields) {
      for (String in : inputs) {
        String text = "{\"v\":" + in + "}";
        String result;
        try {
          Object r = plain.treeToValue(exact.readTree(text), (Class<?>) field[1]);
          Object v = r.getClass().getRecordComponents()[0].getAccessor().invoke(r);
          result = v == null ? "null" : v.getClass().getSimpleName() + ":" + v;
        } catch (Exception e) {
          result = "REFUSED";
        }
        System.out.println("PROBE " + field[0] + " " + in + " " + result);
      }
    }
  }
}
