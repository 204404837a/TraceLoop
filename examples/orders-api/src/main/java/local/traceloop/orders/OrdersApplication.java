package local.traceloop.orders;

import java.util.Map;
import org.springframework.boot.SpringApplication;
import org.springframework.boot.autoconfigure.SpringBootApplication;
import org.springframework.core.env.MapPropertySource;
import org.springframework.http.ResponseEntity;
import org.springframework.web.bind.annotation.GetMapping;
import org.springframework.web.bind.annotation.RestController;

@SpringBootApplication
@RestController
public class OrdersApplication {
    public static void main(String[] args) {
        SpringApplication app = new SpringApplication(OrdersApplication.class);
        // Pin the bind address even if a command line override requests a public listener.
        app.addInitializers(ctx -> ctx.getEnvironment().getPropertySources().addFirst(
                new MapPropertySource("loopback", Map.of("server.address", "127.0.0.1"))));
        app.run(args);
    }

    @GetMapping("/api/info")
    public ResponseEntity<Map<String, String>> info() {
        var response = ResponseEntity.ok();
        String instance = System.getenv("TRACELOOP_INSTANCE");
        if (instance != null && !instance.isBlank()) {
            response.header("X-TraceLoop-Instance", instance);
        }
        return response.body(Map.of("service", "orders-api"));
    }
}
