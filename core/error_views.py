from django.http import JsonResponse
from django.shortcuts import render


def custom_404(request, exception=None):
    """
    Renders a clean JSON 404 response for API callers or a branded CRM 404 error page for browsers.
    """
    accept = request.headers.get('Accept', '')
    if request.path.startswith('/api/') or 'application/json' in accept:
        resp = JsonResponse(
            {
                'status': 'error',
                'code': 404,
                'message': 'The requested endpoint or resource was not found.',
                'path': request.path,
            },
            status=404,
        )
        resp._is_custom_404 = True
        return resp
    resp = render(request, 'core/404.html', {'requested_path': request.path}, status=404)
    resp._is_custom_404 = True
    return resp


def custom_500(request):
    """
    Renders a clean JSON 500 response for API callers or a branded CRM 500 error page for browsers.
    """
    accept = request.headers.get('Accept', '')
    if request.path.startswith('/api/') or 'application/json' in accept:
        return JsonResponse(
            {
                'status': 'error',
                'code': 500,
                'message': 'An internal server error occurred. The engineering team has been alerted.',
            },
            status=500,
        )
    return render(request, 'core/500.html', status=500)
