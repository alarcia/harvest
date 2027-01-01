from reviews import views as reviews
from reviews.models import Review

from .sample import suggestion


def review_suggest(request, pk):
    """The real panel, with the suggestion written here instead of asked for.

    It goes on the row before the real view reads it, and again on
    "Incorporar": the one shown a request earlier was rolled back.
    """
    post = request.POST.copy()
    if post.get("action") in ("suggest", "incorporate") and post.get("rating") in {*"12345"}:
        title, text = suggestion(int(post["rating"]), post.get("notes", ""))
        Review.objects.filter(pk=pk).update(suggestion_title=title, suggestion=text)
        if post["action"] == "suggest":
            post["action"] = "save"
        request.POST = post
    return reviews.review_suggest(request, pk)
