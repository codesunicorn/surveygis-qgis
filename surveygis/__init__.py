def classFactory(iface):
    from .plugin import SurveyGISPlugin

    return SurveyGISPlugin(iface)
