package com.greenwash;

import org.springframework.stereotype.Controller;
import org.springframework.http.ResponseEntity;
import org.springframework.ui.Model;
import org.springframework.web.bind.annotation.ExceptionHandler;
import org.springframework.web.bind.annotation.GetMapping;
import org.springframework.web.bind.annotation.PostMapping;
import org.springframework.web.bind.annotation.RequestParam;
import org.springframework.web.bind.annotation.ResponseBody;
import org.springframework.web.multipart.MaxUploadSizeExceededException;
import org.springframework.web.multipart.MultipartFile;
import org.springframework.web.servlet.mvc.support.RedirectAttributes;

import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import java.util.UUID;

/**
 * 웹 화면 컨트롤러: 탭(검증·DB현황·검색) / 검증 실행 / 결과.
 * 엔진 오류는 예외로 승격되어 오류 배너 또는 전용 오류 화면으로 안내된다.
 */
@Controller
public class VerifyController {

    private static final long MAX_UPLOAD_BYTES = 120L * 1024 * 1024;

    private final PythonApiService api;

    public VerifyController(PythonApiService api) {
        this.api = api;
    }

    @GetMapping("/")
    public String index(@RequestParam(value = "tab", required = false) String tab,
                        @RequestParam(value = "cancelled", required = false) String cancelled,
                        Model model) {
        String active = (tab == null || tab.isBlank()) ? "verify" : tab;
        model.addAttribute("stats", api.stats());
        model.addAttribute("pythonUp", api.ping());
        model.addAttribute("activeTab", active);
        if ("1".equals(cancelled)) {
            model.addAttribute("warning", "처리 취소되었습니다. 파일을 다시 선택해 주세요.");
        }
        if ("stats".equals(active)) {
            model.addAttribute("coverage", api.coverage());
        }
        if ("search".equals(active)) {
            model.addAttribute("productCategories", api.productCategories());
        }
        return "index";
    }

    @PostMapping("/verify")
    public String verify(@RequestParam("file") MultipartFile file,
                         @RequestParam(value = "ocr", required = false) String ocr,
                         @RequestParam(value = "jobId", required = false) String jobId,
                         Model model) {
        if (file.isEmpty()) {
            model.addAttribute("error", "파일을 선택해 주세요.");
            return indexWith("verify", model);
        }
        if (file.getSize() > MAX_UPLOAD_BYTES) {
            model.addAttribute("uploadWarning",
                    "파일이 너무 큽니다. 현재 " + String.format("%.1f", file.getSize() / 1048576.0)
                    + "MB입니다. 최대 120MB까지 업로드할 수 있습니다.");
            return indexWith("verify", model);
        }
        try {
            String safeJobId = (jobId != null && jobId.matches("[A-Za-z0-9_-]{1,80}"))
                    ? jobId : UUID.randomUUID().toString();
            boolean useOcr = ocr != null && !ocr.isBlank()
                    && !"0".equals(ocr) && !"false".equalsIgnoreCase(ocr);
            Map<String, Object> submitted = api.submitJob(
                    file.getBytes(), file.getOriginalFilename(), useOcr, safeJobId);
            model.addAttribute("jobId", safeJobId);
            model.addAttribute("filename", file.getOriginalFilename());
            model.addAttribute("position", submitted.get("position"));
            model.addAttribute("queueSize", submitted.get("queue_size"));
            return "wait";
        } catch (PythonApiService.ApiException e) {
            if ("queue_full".equals(e.getCode())) {
                model.addAttribute("queueTitle", "대기실이 가득 찼습니다");
                model.addAttribute("queueMessage", e.getMessage());
                return "queue";
            }
            if (isUploadBlocked(e)) {
                model.addAttribute("uploadWarning", e.getMessage());
            } else {
                model.addAttribute("error", friendly(e));
            }
            return indexWith("verify", model);
        } catch (Exception e) {
            if (isCancelled(e)) {
                model.addAttribute("warning", "처리 취소되었습니다. 파일을 다시 선택해 주세요.");
            } else {
                model.addAttribute("error", friendly(e));
            }
            return indexWith("verify", model);
        }
    }

    /** 대기 페이지: 새로고침해도 같은 작업을 볼 수 있다. */
    @GetMapping("/verify/wait")
    public String waitPage(@RequestParam(value = "jobId", required = false) String jobId,
                           Model model) {
        if (jobId == null || !jobId.matches("[A-Za-z0-9_-]{1,80}")) {
            return "redirect:/";
        }
        model.addAttribute("jobId", jobId);
        return "wait";
    }

    /** 대기 페이지가 5초마다 호출하는 상태 조회. */
    @GetMapping("/verify/status")
    @ResponseBody
    public ResponseEntity<Map<String, Object>> jobStatus(@RequestParam("jobId") String jobId) {
        try {
            return ResponseEntity.ok(api.jobStatus(jobId));
        } catch (Exception e) {
            Map<String, Object> safe = new LinkedHashMap<>();
            safe.put("status", "error");
            safe.put("message", friendly(e));
            return ResponseEntity.ok(safe);
        }
    }

    /** URL 불러오기·OCR 중 브라우저가 2초마다 호출하는 실시간 페이지 진행률 조회. */
    @GetMapping("/verify/progress")
    @ResponseBody
    public ResponseEntity<Map<String, Object>> jobProgress(@RequestParam("jobId") String jobId) {
        return ResponseEntity.ok(api.jobProgress(jobId));
    }

    /** 완료된 작업 결과를 결과 화면으로 렌더링한다. */
    @GetMapping("/verify/result")
    public String jobResult(@RequestParam("jobId") String jobId, Model model) {
        try {
            Map<String, Object> job = api.jobResult(jobId);
            Object status = job.get("status");
            if ("waiting".equals(status) || "running".equals(status)) {
                return "redirect:/verify/wait?jobId=" + jobId;
            }
            if ("cancelled".equals(status)) {
                model.addAttribute("queueTitle", "처리가 취소되었습니다");
                model.addAttribute("queueMessage", "파일을 다시 선택해 검증을 시작해 주세요.");
                return "queue";
            }
            if ("failed".equals(status)) {
                model.addAttribute("queueTitle", "검증을 완료하지 못했습니다");
                model.addAttribute("queueMessage",
                        job.get("message") == null ? "파일을 다시 확인해 주세요." : job.get("message"));
                return "queue";
            }
            if (!"done".equals(status) || !(job.get("result") instanceof Map)) {
                model.addAttribute("queueTitle", "결과를 불러올 수 없습니다");
                model.addAttribute("queueMessage",
                        job.get("message") == null ? "처리가 완료되지 않았습니다." : job.get("message"));
                return "queue";
            }
            model.addAttribute("result", job.get("result"));
            model.addAttribute("filename", job.get("filename"));
            model.addAttribute("jobId", jobId);
            model.addAttribute("reportMode", "auto");
            model.addAttribute("review", job.get("review"));
            model.addAttribute("reviewStatus",
                    job.get("review_status") == null ? "pending" : job.get("review_status"));
            return "result";
        } catch (PythonApiService.ApiException e) {
            if ("job_not_ready".equals(e.getCode())) {
                return "redirect:/verify/wait?jobId=" + jobId;
            }
            model.addAttribute("queueTitle", "보고서가 만료되었습니다");
            model.addAttribute("queueMessage",
                    "분석 자료는 12시간 후 자동 삭제됩니다. 다시 검증해 주세요.");
            return "queue";
        } catch (Exception e) {
            model.addAttribute("queueTitle", "결과를 불러올 수 없습니다");
            model.addAttribute("queueMessage", friendly(e));
            return "queue";
        }
    }

    /** 사람 검토가 끝난 최종 보고서. */
    @GetMapping("/verify/report")
    public String jobReport(@RequestParam("jobId") String jobId, Model model) {
        try {
            Map<String, Object> job = api.jobResult(jobId);
            if (!"reviewed".equals(job.get("review_status"))) {
                return "redirect:/verify/result?jobId=" + jobId;
            }
            Object finalResult = job.get("final_result");
            if (!(finalResult instanceof Map)) {
                finalResult = job.get("result");
            }
            model.addAttribute("result", finalResult);
            model.addAttribute("filename", job.get("filename"));
            model.addAttribute("jobId", jobId);
            model.addAttribute("reportMode", "final");
            model.addAttribute("review", job.get("review"));
            model.addAttribute("reviewStatus", "reviewed");
            return "report";
        } catch (PythonApiService.ApiException e) {
            model.addAttribute("queueTitle", "보고서가 만료되었습니다");
            model.addAttribute("queueMessage",
                    "분석 자료는 12시간 후 자동 삭제됩니다. 다시 검증해 주세요.");
            return "queue";
        } catch (Exception e) {
            model.addAttribute("queueTitle", "보고서를 불러올 수 없습니다");
            model.addAttribute("queueMessage", friendly(e));
            return "queue";
        }
    }

    /** 자동 분석 결과에 대한 사람 검토를 저장한다. */
    @PostMapping("/verify/review")
    public String review(@RequestParam Map<String, String> params, Model model) {
        String jobId = params.get("jobId");
        String reviewer = params.get("reviewer");
        String comment = params.get("comment");
        if (jobId == null || jobId.isBlank()) {
            model.addAttribute("queueTitle", "검토를 저장하지 못했습니다");
            model.addAttribute("queueMessage", "작업 ID가 없습니다. 다시 검증해 주세요.");
            return "queue";
        }
        Map<String, String> decisions = new LinkedHashMap<>();
        for (Map.Entry<String, String> entry : params.entrySet()) {
            if (entry.getKey().startsWith("verdict_")) {
                decisions.put(entry.getKey().substring("verdict_".length()), entry.getValue());
            }
        }
        try {
            api.reviewJob(jobId, reviewer, comment, decisions);
            return "redirect:/verify/report?jobId=" + jobId;
        } catch (Exception e) {
            model.addAttribute("queueTitle", "검토를 저장하지 못했습니다");
            model.addAttribute("queueMessage", friendly(e));
            return "queue";
        }
    }

    /** 브라우저의 '처리 취소' → Python 작업 취소. */
    @PostMapping("/verify/cancel")
    @ResponseBody
    public ResponseEntity<Void> cancel(@RequestParam(value = "jobId", required = false) String jobId) {
        try {
            api.cancel(jobId);
        } catch (Exception ignored) {
            // 작업이 이미 끝났거나 Python이 잠시 응답하지 않아도 화면은 취소로 처리한다.
        }
        return ResponseEntity.noContent().build();
    }

    @PostMapping("/verify-text")
    public String verifyText(@RequestParam("text") String text,
                             @RequestParam(value = "source", required = false) String source,
                             Model model) {
        if (text == null || text.isBlank()) {
            model.addAttribute("error", "검증할 문구를 입력해 주세요.");
            return indexWith("verify", model);
        }
        try {
            Map<String, Object> result = api.verifyText(text);
            model.addAttribute("result", result);
            model.addAttribute("filename",
                    (source == null || source.isBlank()) ? "(직접 입력)" : source);
            model.addAttribute("inputText", text);
            model.addAttribute("reportMode", "text");
            model.addAttribute("reviewStatus", "none");
            return "result";
        } catch (Exception e) {
            model.addAttribute("error", friendly(e));
            return indexWith("verify", model);
        }
    }

    /** 결과 화면에서 직접 고른 제품으로 다시 판정한다 (작업 텍스트 또는 입력 텍스트 사용). */
    @PostMapping("/verify/rejudge")
    public String rejudge(@RequestParam Map<String, String> params, Model model) {
        String productId = params.get("productId");
        String jobId = params.get("jobId");
        String text = params.get("text");
        String source = params.get("source");
        try {
            if (jobId != null && !jobId.isBlank()) {
                Map<String, Object> job = api.rejudgeJob(jobId, productId);
                model.addAttribute("result", job.get("result"));
                model.addAttribute("filename", job.get("filename"));
                model.addAttribute("jobId", jobId);
                model.addAttribute("reportMode", "auto");
                model.addAttribute("reviewStatus", "pending");
                return "result";
            }
            if (text == null || text.isBlank()) {
                model.addAttribute("error", "다시 판정할 텍스트가 없습니다. 파일을 다시 올려 주세요.");
                return indexWith("verify", model);
            }
            Map<String, Object> result = api.verifyText(text, productId);
            model.addAttribute("result", result);
            model.addAttribute("filename",
                    (source == null || source.isBlank()) ? "(직접 입력)" : source);
            model.addAttribute("inputText", text);
            model.addAttribute("reportMode", "text");
            model.addAttribute("reviewStatus", "none");
            return "result";
        } catch (Exception e) {
            if (jobId != null && !jobId.isBlank()) {
                model.addAttribute("queueTitle", "다시 판정하지 못했습니다");
                model.addAttribute("queueMessage", friendly(e));
                return "queue";
            }
            model.addAttribute("error", friendly(e));
            return indexWith("verify", model);
        }
    }

    /** 결과 화면의 제품 검색 팝업용 JSON 중계. */
    @GetMapping("/api/product-search")
    @ResponseBody
    public Object productSearch(@RequestParam(value = "q", required = false) String q) {
        try {
            Map<String, Object> res = api.search(
                    q == null ? "" : q, "", "", "", "", "all", "name", "asc", 1, 10);
            Object items = res.get("items");
            return items == null ? List.of() : items;
        } catch (Exception e) {
            return List.of();
        }
    }

    /** 사용자가 지정한 URL 1개만 읽어 미리보기를 만든다. 링크 탐색은 하지 않는다. */
    @PostMapping("/fetch-url")
    public String fetchUrl(@RequestParam("url") String url,
                           @RequestParam(value = "jobId", required = false) String jobId,
                           jakarta.servlet.http.HttpServletRequest request,
                           Model model) {
        model.addAttribute("urlValue", url == null ? "" : url);
        if (url == null || url.isBlank()) {
            model.addAttribute("error", "URL을 입력해 주세요.");
            return indexWith("verify", model);
        }
        String fetchJobId = (jobId == null || jobId.isBlank()) ? UUID.randomUUID().toString() : jobId;
        String forwarded = request.getHeader("X-Forwarded-For");
        String clientIp = (forwarded != null && !forwarded.isBlank())
                ? forwarded.split(",")[0].trim() : request.getRemoteAddr();
        try {
            model.addAttribute("fetched", api.fetchUrl(url, fetchJobId, clientIp));
        } catch (Exception e) {
            if (isUploadBlocked(e)) {
                model.addAttribute("uploadWarning", e.getMessage());
            } else {
                model.addAttribute("error", friendly(e));
            }
        }
        return indexWith("verify", model);
    }

    @GetMapping("/search")
    public String search(@RequestParam(value = "q", required = false) String q,
                         @RequestParam(value = "scheme", required = false) String scheme,
                         @RequestParam(value = "status", required = false) String status,
                         @RequestParam(value = "cert_no", required = false) String certNo,
                         @RequestParam(value = "category", required = false) String category,
                         @RequestParam(value = "search_scope", required = false) String searchScope,
                         @RequestParam(value = "sort", required = false) String sort,
                         @RequestParam(value = "order", required = false) String order,
                         @RequestParam(value = "page", required = false, defaultValue = "1") int page,
                         @RequestParam(value = "limit", required = false, defaultValue = "50") int limit,
                         Model model) {
        String safeScope = (searchScope == null || searchScope.isBlank()) ? "all" : searchScope;
        String safeSort = (sort == null || sort.isBlank()) ? "name" : sort;
        String safeOrder = (order == null || order.isBlank()) ? "asc" : order;
        int safePage = Math.max(1, page);
        int safeLimit = Math.min(200, Math.max(10, limit));

        boolean emptyQuery = q == null || q.isBlank();
        boolean emptyFilter = (scheme == null || scheme.isBlank())
                && (status == null || status.isBlank())
                && (certNo == null || certNo.isBlank())
                && (category == null || category.isBlank());
        if (emptyQuery && emptyFilter) {
            model.addAttribute("error", "검색어 또는 필터를 입력해 주세요.");
            model.addAttribute("query", q);
            model.addAttribute("category", category);
            model.addAttribute("searchScope", safeScope);
            model.addAttribute("sort", safeSort);
            model.addAttribute("order", safeOrder);
            model.addAttribute("page", safePage);
            model.addAttribute("limit", safeLimit);
            return indexWith("search", model);
        }
        try {
            model.addAttribute("query", q);
            model.addAttribute("scheme", scheme);
            model.addAttribute("status", status);
            model.addAttribute("certNo", certNo);
            model.addAttribute("category", category);
            model.addAttribute("searchScope", safeScope);
            model.addAttribute("sort", safeSort);
            model.addAttribute("order", safeOrder);
            model.addAttribute("page", safePage);
            model.addAttribute("limit", safeLimit);
            model.addAttribute("searchResult", api.search(
                    q, scheme, status, certNo, category, safeScope, safeSort,
                    safeOrder, safePage, safeLimit));
        } catch (Exception e) {
            model.addAttribute("error", "검색 오류: " + friendly(e));
        }
        return indexWith("search", model);
    }

    /** 업로드 용량 초과 — 인덱스로 돌려보내고 배너로 안내. */
    @ExceptionHandler(MaxUploadSizeExceededException.class)
    public String tooLarge(MaxUploadSizeExceededException e, RedirectAttributes ra) {
        ra.addFlashAttribute("warning", "파일이 너무 큽니다. 최대 120MB까지 업로드할 수 있습니다.");
        return "redirect:/";
    }

    /** 그 외 예상 밖 오류 — 전용 오류 화면. */
    @ExceptionHandler(Exception.class)
    public String generic(Exception e, Model model) {
        model.addAttribute("message", "처리 중 오류가 발생했습니다: "
                + (e.getMessage() == null ? e.getClass().getSimpleName() : e.getMessage()));
        return "error";
    }

    private String friendly(Exception e) {
        String msg = e.getMessage() == null ? e.getClass().getSimpleName() : e.getMessage();
        if (msg.contains("Connection refused") || msg.contains("ConnectException")) {
            return "검증 엔진(Python API)에 연결할 수 없습니다. python api.py 를 먼저 실행해 주세요.";
        }
        if (msg.contains("timed out") || msg.contains("Timeout")) {
            return "처리 시간이 초과되었습니다. 파일이 크면 시간이 걸릴 수 있습니다.";
        }
        return "검증 중 오류: " + msg;
    }

    private boolean isCancelled(Exception e) {
        String msg = e.getMessage() == null ? "" : e.getMessage();
        return msg.contains("취소") || msg.contains("cancelled");
    }

    /** PDF 쪽수 한도 초과는 일반 오류가 아니라 업로드 차단 경고로 보여 준다. */
    private boolean isUploadBlocked(Exception e) {
        if (!(e instanceof PythonApiService.ApiException)) {
            return false;
        }
        String code = ((PythonApiService.ApiException) e).getCode();
        return "pdf_too_many_pages".equals(code)
                || "scan_pdf_too_many_pages".equals(code)
                || "pdf_too_large".equals(code)
                || "scan_pdf_too_large".equals(code);
    }

    /** index 화면으로 돌아갈 때 공통 모델(통계·엔진 상태·활성 탭)을 채운다. */
    private String indexWith(String tab, Model model) {
        model.addAttribute("stats", api.stats());
        model.addAttribute("pythonUp", api.ping());
        model.addAttribute("activeTab", tab);
        if ("search".equals(tab) && !model.containsAttribute("productCategories")) {
            model.addAttribute("productCategories", api.productCategories());
        }
        return "index";
    }
}
