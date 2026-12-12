package com.greenwash;

import com.fasterxml.jackson.core.type.TypeReference;
import com.fasterxml.jackson.databind.ObjectMapper;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.stereotype.Service;
import org.springframework.web.multipart.MultipartFile;

import java.net.URI;
import java.net.URLEncoder;
import java.net.http.HttpClient;
import java.net.http.HttpRequest;
import java.net.http.HttpResponse;
import java.nio.charset.StandardCharsets;
import java.time.Duration;
import java.util.LinkedHashMap;
import java.util.Map;
import java.util.UUID;

/**
 * Python(Flask) 검증 API를 호출하는 서비스.
 * Java 웹앱은 화면 담당, 실제 검증 엔진은 Python이 수행한다.
 */
@Service
public class PythonApiService {

    private final String baseUrl;
    private final HttpClient http = HttpClient.newBuilder()
            .connectTimeout(Duration.ofSeconds(5))
            .build();
    private final ObjectMapper mapper = new ObjectMapper();

    public PythonApiService(@Value("${python.api.url:http://localhost:5000}") String baseUrl) {
        this.baseUrl = baseUrl;
    }

    /** Python API가 code와 error를 함께 돌려줄 때 코드를 보존한다. */
    public static class ApiException extends Exception {
        private final String code;

        public ApiException(String code, String message) {
            super(message);
            this.code = code == null ? "" : code;
        }

        public String getCode() {
            return code;
        }
    }

    /**
     * 공통 응답 파서: HTTP 상태코드와 error 키를 모두 검사한다.
     * Python이 400/500을 돌려줬는데 여기서 무시하면, 결과 화면이
     * 없는 필드를 읽다가 화이트라벨 500이 되므로 반드시 예외로 승격한다.
     */
    private Map<String, Object> readResponse(HttpResponse<String> res, String action) throws Exception {
        Map<String, Object> m = mapper.readValue(res.body() == null ? "{}" : res.body(),
                new TypeReference<Map<String, Object>>() {});
        Object err = m.get("error");
        if (err != null) {
            Object code = m.get("code");
            throw new ApiException(code == null ? "" : String.valueOf(code), String.valueOf(err));
        }
        if (res.statusCode() / 100 != 2) {
            throw new IllegalStateException(action + " 요청 실패 (HTTP " + res.statusCode() + ")");
        }
        return m;
    }

    /** 파일 업로드 검증 (multipart/form-data). PDF는 Python 쪽에서 텍스트/OCR 추출. */
    public Map<String, Object> verify(byte[] data, String filename, boolean useOcr) throws Exception {
        return verify(data, filename, useOcr, null);
    }

    /** 파일 업로드 검증 + 작업 ID. 취소 요청을 Python까지 전달한다. */
    public Map<String, Object> verify(byte[] data, String filename, boolean useOcr,
                                      String jobId) throws Exception {
        if (data == null || data.length == 0) {
            throw new IllegalArgumentException("업로드된 파일이 비어 있습니다.");
        }
        String boundary = "--greenwash" + UUID.randomUUID();
        byte[] body = buildMultipart(boundary, "file", filename, contentType(filename), data);

        HttpRequest.Builder builder = HttpRequest.newBuilder()
                .uri(URI.create(baseUrl + "/api/verify?ocr=" + (useOcr ? "1" : "0")))
                .header("Content-Type", "multipart/form-data; boundary=" + boundary)
                .POST(HttpRequest.BodyPublishers.ofByteArray(body));
        if (jobId != null && !jobId.isBlank()) {
            builder.header("X-Job-Id", jobId);
        }
        HttpResponse<String> res = http.send(builder.build(), HttpResponse.BodyHandlers.ofString());
        return readResponse(res, "검증");
    }

    /** 검증 작업을 Python 대기열에 넣고 즉시 작업 정보를 받는다. */
    public Map<String, Object> submitJob(byte[] data, String filename, boolean useOcr,
                                         String jobId) throws Exception {
        if (data == null || data.length == 0) {
            throw new IllegalArgumentException("업로드된 파일이 비어 있습니다.");
        }
        String boundary = "--greenwash" + UUID.randomUUID();
        byte[] body = buildMultipart(boundary, "file", filename, contentType(filename), data);

        HttpRequest.Builder builder = HttpRequest.newBuilder()
                .uri(URI.create(baseUrl + "/api/jobs?ocr=" + (useOcr ? "1" : "0")))
                .header("Content-Type", "multipart/form-data; boundary=" + boundary)
                .POST(HttpRequest.BodyPublishers.ofByteArray(body));
        if (jobId != null && !jobId.isBlank()) {
            builder.header("X-Job-Id", jobId);
        }
        HttpResponse<String> res = http.send(builder.build(), HttpResponse.BodyHandlers.ofString());
        return readResponse(res, "작업 등록");
    }

    /** 대기열 작업 상태를 조회한다. */
    public Map<String, Object> jobStatus(String jobId) throws Exception {
        String encoded = URLEncoder.encode(jobId == null ? "" : jobId, StandardCharsets.UTF_8);
        HttpRequest request = HttpRequest.newBuilder()
                .uri(URI.create(baseUrl + "/api/jobs/" + encoded))
                .timeout(Duration.ofSeconds(10))
                .GET().build();
        HttpResponse<String> res = http.send(request, HttpResponse.BodyHandlers.ofString());
        return readResponse(res, "작업 상태");
    }

    /** 진행 중인 URL 읽기·OCR 작업의 페이지별 진행률을 조회한다. */
    public Map<String, Object> jobProgress(String jobId) {
        Map<String, Object> fallback = Map.of("stage", "idle", "done", 0, "total", 0, "message", "");
        if (jobId == null || jobId.isBlank()) {
            return fallback;
        }
        try {
            String encoded = URLEncoder.encode(jobId, StandardCharsets.UTF_8);
            HttpRequest request = HttpRequest.newBuilder()
                    .uri(URI.create(baseUrl + "/api/progress/" + encoded))
                    .timeout(Duration.ofSeconds(5))
                    .GET().build();
            HttpResponse<String> res = http.send(request, HttpResponse.BodyHandlers.ofString());
            if (res.statusCode() / 100 != 2) {
                return fallback;
            }
            return mapper.readValue(res.body() == null ? "{}" : res.body(),
                    new TypeReference<Map<String, Object>>() {});
        } catch (Exception e) {
            return fallback;
        }
    }

    /** 완료된 작업 결과를 가져온다. */
    public Map<String, Object> jobResult(String jobId) throws Exception {
        String encoded = URLEncoder.encode(jobId == null ? "" : jobId, StandardCharsets.UTF_8);
        HttpRequest request = HttpRequest.newBuilder()
                .uri(URI.create(baseUrl + "/api/jobs/" + encoded + "/result"))
                .GET().build();
        HttpResponse<String> res = http.send(request, HttpResponse.BodyHandlers.ofString());
        return readResponse(res, "작업 결과");
    }

    /** 사람 검토 결과와 최종 결과를 Python에 저장한다. */
    public Map<String, Object> reviewJob(String jobId, String reviewer, String comment,
                                         Map<String, String> decisions) throws Exception {
        String encoded = URLEncoder.encode(jobId == null ? "" : jobId, StandardCharsets.UTF_8);
        LinkedHashMap<String, Object> payload = new LinkedHashMap<>();
        payload.put("reviewer", reviewer == null ? "" : reviewer);
        payload.put("comment", comment == null ? "" : comment);
        payload.put("decisions", decisions == null ? Map.of() : decisions);
        String json = mapper.writeValueAsString(payload);
        HttpRequest request = HttpRequest.newBuilder()
                .uri(URI.create(baseUrl + "/api/jobs/" + encoded + "/review"))
                .header("Content-Type", "application/json")
                .POST(HttpRequest.BodyPublishers.ofString(json, StandardCharsets.UTF_8))
                .build();
        HttpResponse<String> res = http.send(request, HttpResponse.BodyHandlers.ofString());
        return readResponse(res, "검토 저장");
    }

    /** 진행 중인 검증/OCR 작업을 취소한다. */
    public void cancel(String jobId) throws Exception {
        if (jobId == null || jobId.isBlank()) {
            return;
        }
        String encoded = URLEncoder.encode(jobId, StandardCharsets.UTF_8);
        HttpRequest request = HttpRequest.newBuilder()
                .uri(URI.create(baseUrl + "/api/jobs/" + encoded + "/cancel"))
                .timeout(Duration.ofSeconds(10))
                .POST(HttpRequest.BodyPublishers.noBody())
                .build();
        http.send(request, HttpResponse.BodyHandlers.ofString());
    }

    /** 사용자가 지정한 URL 1개에서 검증 텍스트를 가져온다. */
    public Map<String, Object> fetchUrl(String url) throws Exception {
        return fetchUrl(url, null, null);
    }

    /** jobId와 클라이언트 IP를 Python에 전달해 취소·빈도 제한에 쓴다. */
    public Map<String, Object> fetchUrl(String url, String jobId, String clientIp) throws Exception {
        String json = mapper.writeValueAsString(Map.of("url", url));
        HttpRequest.Builder builder = HttpRequest.newBuilder()
                .uri(URI.create(baseUrl + "/api/fetch-url"))
                .header("Content-Type", "application/json")
                .POST(HttpRequest.BodyPublishers.ofString(json, StandardCharsets.UTF_8));
        if (jobId != null && !jobId.isBlank()) {
            builder.header("X-Job-Id", jobId);
        }
        if (clientIp != null && !clientIp.isBlank()) {
            builder.header("X-Forwarded-For", clientIp);
        }
        HttpRequest request = builder.build();
        HttpResponse<String> res = http.send(request, HttpResponse.BodyHandlers.ofString(StandardCharsets.UTF_8));
        return readResponse(res, "URL 읽기");
    }

    /** 확장자에 맞는 multipart Content-Type. Python은 파일명도 함께 보고 판별한다. */
    private String contentType(String filename) {
        String name = filename == null ? "" : filename.toLowerCase();
        if (name.endsWith(".pdf")) return "application/pdf";
        if (name.endsWith(".docx")) {
            return "application/vnd.openxmlformats-officedocument.wordprocessingml.document";
        }
        if (name.endsWith(".xlsx") || name.endsWith(".xlsm")) {
            return "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet";
        }
        if (name.endsWith(".html") || name.endsWith(".htm")) return "text/html";
        if (name.endsWith(".jpg") || name.endsWith(".jpeg")) return "image/jpeg";
        if (name.endsWith(".png")) return "image/png";
        if (name.endsWith(".tif") || name.endsWith(".tiff")) return "image/tiff";
        if (name.endsWith(".webp")) return "image/webp";
        if (name.endsWith(".bmp")) return "image/bmp";
        if (name.endsWith(".txt") || name.endsWith(".csv") || name.endsWith(".md")
                || name.endsWith(".json") || name.endsWith(".xml")
                || name.endsWith(".rtf") || name.endsWith(".log")
                || name.endsWith(".tsv")) {
            return "text/plain";
        }
        return "application/octet-stream";
    }

    /** 선택한 제품으로 완료된 작업을 다시 판정한다. */
    public Map<String, Object> rejudgeJob(String jobId, String productId) throws Exception {
        String encoded = URLEncoder.encode(jobId == null ? "" : jobId, StandardCharsets.UTF_8);
        String json = mapper.writeValueAsString(Map.of("product_id", productId));
        HttpRequest request = HttpRequest.newBuilder()
                .uri(URI.create(baseUrl + "/api/jobs/" + encoded + "/rejudge"))
                .header("Content-Type", "application/json")
                .POST(HttpRequest.BodyPublishers.ofString(json, StandardCharsets.UTF_8))
                .build();
        HttpResponse<String> res = http.send(request, HttpResponse.BodyHandlers.ofString());
        return readResponse(res, "다시 판정");
    }

    /** 텍스트 직접 검증. */
    public Map<String, Object> verifyText(String text) throws Exception {
        return verifyText(text, null);
    }

    /** 텍스트 직접 검증 (선택 제품 강제 지정 가능). */
    public Map<String, Object> verifyText(String text, String productId) throws Exception {
        Map<String, Object> payload = new LinkedHashMap<>();
        payload.put("text", text);
        if (productId != null && !productId.isBlank()) {
            payload.put("product_id", productId);
        }
        String json = mapper.writeValueAsString(payload);
        HttpRequest request = HttpRequest.newBuilder()
                .uri(URI.create(baseUrl + "/api/verify"))
                .header("Content-Type", "application/json")
                .POST(HttpRequest.BodyPublishers.ofString(json))
                .build();
        HttpResponse<String> res = http.send(request, HttpResponse.BodyHandlers.ofString());
        return readResponse(res, "텍스트 검증");
    }

    /** DB 통계. 엔진이 죽어도 화면이 깨지지 않도록 0으로 채운 안전 값을 돌려준다. */
    public Map<String, Object> stats() {
        Map<String, Object> safe = new LinkedHashMap<>();
        for (String key : new String[]{"products", "certifications", "prices", "carbon", "merge_report"}) {
            safe.put(key, 0);
        }
        safe.put("sources", java.util.List.of());
        safe.put("db_size_mb", 0);
        try {
            HttpRequest request = HttpRequest.newBuilder()
                    .uri(URI.create(baseUrl + "/api/stats"))
                    .timeout(Duration.ofSeconds(15))
                    .GET().build();
            HttpResponse<String> res = http.send(request, HttpResponse.BodyHandlers.ofString());
            Map<String, Object> m = readResponse(res, "통계");
            for (String key : new String[]{"products", "certifications", "prices", "carbon", "merge_report"}) {
                Object v = m.get(key);
                safe.put(key, v == null ? 0 : v);
            }
            Object sources = m.get("sources");
            safe.put("sources", sources == null ? java.util.List.of() : sources);
            Object size = m.get("db_size_mb");
            safe.put("db_size_mb", size == null ? 0 : size);
            return safe;
        } catch (Exception e) {
            safe.put("engine_error", e.getMessage() == null ? e.getClass().getSimpleName() : e.getMessage());
            return safe;
        }
    }

    /** 제품 검색. */
    public Map<String, Object> search(String q) throws Exception {
        return search(q, "", "", "", "", "all", "name", "asc", 1, 50);
    }

    /** 제품 검색 + 분류·범위·정렬·페이지 필터. */
    public Map<String, Object> search(String q, String scheme, String status, String certNo,
                                      String category, String scope, String sort,
                                      String order, int page, int limit) throws Exception {
        String url = baseUrl + "/api/products/search?q=" + encode(q)
                + "&scheme=" + encode(scheme)
                + "&status=" + encode(status)
                + "&cert_no=" + encode(certNo)
                + "&category=" + encode(category)
                + "&scope=" + encode(scope)
                + "&sort=" + encode(sort)
                + "&order=" + encode(order)
                + "&page=" + page
                + "&limit=" + limit;
        HttpRequest request = HttpRequest.newBuilder()
                .uri(URI.create(url))
                .GET().build();
        HttpResponse<String> res = http.send(request, HttpResponse.BodyHandlers.ofString());
        return readResponse(res, "검색");
    }

    /** 제품 분류 목록과 건수. */
    public Map<String, Object> productCategories() {
        return getMap(baseUrl + "/api/product-categories", "제품 분류");
    }

    /** 인증 목록 검색. */
    public Map<String, Object> certifications(String q, String scope, String attribute, String support) {
        String url = baseUrl + "/api/certifications?q=" + encode(q)
                + "&scope=" + encode(scope)
                + "&attribute=" + encode(attribute)
                + "&support=" + encode(support);
        return getMap(url, "인증 목록");
    }

    /** 인증 커버리지. */
    public Map<String, Object> coverage() {
        return getMap(baseUrl + "/api/coverage", "커버리지");
    }

    /** 정확도 리포트. */
    public Map<String, Object> accuracy() {
        return getMap(baseUrl + "/api/accuracy", "정확도");
    }

    private String encode(String value) {
        return java.net.URLEncoder.encode(value == null ? "" : value, StandardCharsets.UTF_8);
    }

    private Map<String, Object> getMap(String url, String action) {
        Map<String, Object> safe = new LinkedHashMap<>();
        try {
            HttpRequest request = HttpRequest.newBuilder()
                    .uri(URI.create(url))
                    .timeout(Duration.ofSeconds(15))
                    .GET().build();
            HttpResponse<String> res = http.send(request, HttpResponse.BodyHandlers.ofString());
            return readResponse(res, action);
        } catch (Exception e) {
            safe.put("engine_error", e.getMessage() == null ? e.getClass().getSimpleName() : e.getMessage());
            return safe;
        }
    }

    private byte[] buildMultipart(String boundary, String field, String filename,
                                  String contentType, byte[] data) throws Exception {
        String safeName = filename == null ? "upload.txt" : filename.replace("\"", "'");
        String head = "--" + boundary + "\r\n"
                + "Content-Disposition: form-data; name=\"" + field + "\"; filename=\"" + safeName + "\"\r\n"
                + "Content-Type: " + contentType + "\r\n\r\n";
        String tail = "\r\n--" + boundary + "--\r\n";
        byte[] h = head.getBytes(StandardCharsets.UTF_8);
        byte[] t = tail.getBytes(StandardCharsets.UTF_8);
        byte[] out = new byte[h.length + data.length + t.length];
        System.arraycopy(h, 0, out, 0, h.length);
        System.arraycopy(data, 0, out, h.length, data.length);
        System.arraycopy(t, 0, out, h.length + data.length, t.length);
        return out;
    }

    /** 헬스체크 (Python API 살아있는지). */
    public boolean ping() {
        try {
            HttpRequest request = HttpRequest.newBuilder()
                    .uri(URI.create(baseUrl + "/api/health"))
                    .timeout(Duration.ofSeconds(5))
                    .GET().build();
            HttpResponse<String> res = http.send(request, HttpResponse.BodyHandlers.ofString());
            return res.body() != null && res.body().contains("\"ok\"");
        } catch (Exception e) {
            return false;
        }
    }
}
